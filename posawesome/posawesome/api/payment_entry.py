# Copyright (c) 2021, Youssef Restom and contributors
# For license information, please see license.txt

import frappe
import erpnext
import json
from frappe import _
from frappe.utils import nowdate, getdate, flt
from erpnext.accounts.party import get_party_account
from erpnext.accounts.utils import get_account_currency
from erpnext.accounts.doctype.journal_entry.journal_entry import (
    get_default_bank_cash_account,
)
from erpnext.setup.utils import get_exchange_rate
from erpnext.accounts.doctype.bank_account.bank_account import get_party_bank_account
from posawesome.posawesome.api.m_pesa import submit_mpesa_payment
from erpnext.accounts.utils import QueryPaymentLedger, get_outstanding_invoices as _get_outstanding_invoices


def create_payment_entry(
    company,
    customer,
    amount,
    currency,
    mode_of_payment,
    reference_date=None,
    reference_no=None,
    posting_date=None,
    cost_center=None,
    submit=0,
):
    # FIX: Temporarily ignore permissions for POS users
    # This bypasses Bank Account and other permission checks
    # Store original state to restore later
    original_ignore_permissions = frappe.flags.ignore_permissions
    frappe.flags.ignore_permissions = True
    
    try:
        # TODO : need to have a better way to handle currency
        date = nowdate() if not posting_date else posting_date
        party_type = "Customer"
        party_account = get_party_account(party_type, customer, company)
        party_account_currency = get_account_currency(party_account)
        if party_account_currency != currency:
            frappe.throw(
                _(
                    "Currency is not correct, party account currency is {party_account_currency} and transaction currency is {currency}"
                ).format(party_account_currency=party_account_currency, currency=currency)
            )
        payment_type = "Receive"

        bank = get_bank_cash_account(company, mode_of_payment)
        company_currency = frappe.get_value("Company", company, "default_currency")
        conversion_rate = get_exchange_rate(
            currency, company_currency, date, "for_selling")
        paid_amount, received_amount = set_paid_amount_and_received_amount(
            party_account_currency, bank, amount, payment_type, None, conversion_rate
        )

        pe = frappe.new_doc("Payment Entry")
        # FIX: Set ignore_permissions flag early to bypass Bank Account permission checks
        # This allows POS users without Bank Account read permissions to create payments
        pe.flags.ignore_permissions = True
        
        pe.payment_type = payment_type
        pe.company = company
        pe.cost_center = cost_center or erpnext.get_default_cost_center(company)
        pe.posting_date = date
        pe.mode_of_payment = mode_of_payment
        pe.party_type = party_type
        pe.party = customer

        pe.paid_from = party_account if payment_type == "Receive" else bank.account
        pe.paid_to = party_account if payment_type == "Pay" else bank.account
        pe.paid_from_account_currency = (
            party_account_currency if payment_type == "Receive" else bank.account_currency
        )
        pe.paid_to_account_currency = (
            party_account_currency if payment_type == "Pay" else bank.account_currency
        )
        pe.paid_amount = paid_amount
        pe.received_amount = received_amount
        pe.letter_head = frappe.get_value(
            "Company", company, "default_letter_head")
        pe.reference_date = reference_date
        pe.reference_no = reference_no
        
        # FIX: Set bank account data manually without calling set_bank_account_data()
        # to avoid permission checks on Bank Account doctype
        if pe.party_type in ["Customer", "Supplier"]:
            bank_account = get_party_bank_account(pe.party_type, pe.party)
            if bank_account:
                pe.set("bank_account", bank_account)
                # Manually fetch bank account details without permission check
                bank_data = frappe.db.get_value(
                    "Bank Account",
                    bank_account,
                    ["account", "bank", "bank_account_no"],
                    as_dict=True
                )
                if bank_data:
                    pe.bank = bank_data.bank
                    pe.bank_account_no = bank_data.bank_account_no
                    # Set party bank account if needed
                    if payment_type == "Receive":
                        pe.party_bank_account = bank_account
                    else:
                        pe.paid_from_account_type = frappe.db.get_value("Account", bank_data.account, "account_type")

        pe.setup_party_account_field()
        pe.set_missing_values()

        if party_account and bank:
            pe.set_amounts()
        
        # FIX: Insert with retry logic to handle Series deadlocks
        # This is common in high-concurrency environments (multiple POS terminals)
        max_retries = 3
        retry_count = 0
        last_error = None
        
        while retry_count < max_retries:
            try:
                pe.insert(ignore_permissions=True)
                break  # Success, exit retry loop
            except frappe.QueryDeadlockError as e:
                retry_count += 1
                last_error = e
                if retry_count < max_retries:
                    # Wait with exponential backoff + random jitter
                    import time
                    import random
                    wait_time = (2 ** retry_count) * 0.1 + random.uniform(0, 0.1)
                    time.sleep(wait_time)
                    frappe.log_error(
                        f"Payment Entry insert retry {retry_count}/{max_retries} after deadlock",
                        "POS Payment Entry Retry"
                    )
                else:
                    # Max retries reached, raise the error
                    raise last_error
        
        if submit:
            # submit() ejecuta on_submit, que genera GL Entry y Payment Ledger Entry
            pe.submit()
            frappe.db.commit()
        
        # Reload to get accurate values after commit
        pe.reload()
        
        # Return a dict with fields needed for reconciliation
        return {
            "name": pe.name,
            "posting_date": pe.posting_date,
            "paid_amount": pe.paid_amount,
            "unallocated_amount": pe.paid_amount,  # Full amount since no references yet
            "currency": pe.paid_from_account_currency or pe.company_currency,
        }
    
    finally:
        # FIX: Always restore original permission state
        frappe.flags.ignore_permissions = original_ignore_permissions


def get_bank_cash_account(company, mode_of_payment, bank_account=None):
    bank = get_default_bank_cash_account(
        company, "Bank", mode_of_payment=mode_of_payment, account=bank_account
    )

    if not bank:
        bank = get_default_bank_cash_account(
            company, "Cash", mode_of_payment=mode_of_payment, account=bank_account
        )

    return bank


def set_paid_amount_and_received_amount(
    party_account_currency,
    bank,
    outstanding_amount,
    payment_type,
    bank_amount,
    conversion_rate,
):
    paid_amount = received_amount = 0
    if party_account_currency == bank.account_currency:
        paid_amount = received_amount = abs(outstanding_amount)
    elif payment_type == "Receive":
        paid_amount = abs(outstanding_amount)
        if bank_amount:
            received_amount = bank_amount
        else:
            received_amount = paid_amount * conversion_rate

    else:
        received_amount = abs(outstanding_amount)
        if bank_amount:
            paid_amount = bank_amount
        else:
            # if party account currency and bank currency is different then populate paid amount as well
            paid_amount = received_amount * conversion_rate

    return paid_amount, received_amount


@frappe.whitelist()
def get_outstanding_invoices(company, currency, customer=None, pos_profile_name=None):
    filters = {
        "company": company,
        "outstanding_amount": (">", 0),
        "docstatus": 1,
        "is_return": 0,
        "currency": currency,
    }
    if customer:
        precision = frappe.get_precision(
            "Sales Invoice", "outstanding_amount") or 2
        # FIX: ERPNext v16 expects account as list, not string
        party_account = get_party_account("Customer", customer, company)
        outstanding_invoices = _get_outstanding_invoices(
            party_type="Customer",
            party=customer,
            account=[party_account] if party_account else None,
        )
        invoices_list = []
        customer_name = frappe.get_cached_value(
            "Customer", customer, "customer_name")
        for invoice in outstanding_invoices:
            if invoice.get("currency") == currency:
                # Sin filtrar por pos_profile: el cliente puede tener facturas de otro PAD.
                outstanding_amount = invoice.outstanding_amount
                if outstanding_amount > 0.5 / (10**precision):
                    invoice_dict = {
                        "name": invoice.get("voucher_no"),
                        "customer": customer,
                        "customer_name": customer_name,
                        "outstanding_amount": invoice.get("outstanding_amount"),
                        "grand_total": invoice.get("invoice_amount"),
                        "due_date": invoice.get("due_date"),
                        "posting_date": invoice.get("posting_date"),
                        "currency": invoice.get("currency"),
                        "pos_profile": frappe.get_cached_value(
                            "Sales Invoice", invoice.get("voucher_no"), "pos_profile"
                        ),
                    }
                    invoices_list.append(invoice_dict)
        return invoices_list
    else:
        filters = {
            "company": company,
            "outstanding_amount": (">", 0),
            "docstatus": 1,
            "is_return": 0,
            "currency": currency,
        }
        if customer:
            filters.update({"customer": customer})
        if pos_profile_name:
            filters.update({"pos_profile": pos_profile_name})
        invoices = frappe.get_all(
            "Sales Invoice",
            filters=filters,
            fields=[
                "name",
                "customer",
                "customer_name",
                "outstanding_amount",
                "grand_total",
                "due_date",
                "posting_date",
                "currency",
                "pos_profile",
            ],
            order_by="due_date asc",
        )
        return invoices


@frappe.whitelist()
def get_unallocated_payments(customer, company, currency, mode_of_payment=None):
    filters = {
        "party": customer,
        "company": company,
        "docstatus": 1,
        "party_type": "Customer",
        "payment_type": "Receive",
        "unallocated_amount": [">", 0],
        "paid_from_account_currency": currency,
    }
    if mode_of_payment:
        filters.update({"mode_of_payment": mode_of_payment})
    unallocated_payment = frappe.get_all(
        "Payment Entry",
        filters=filters,
        fields=[
            "name",
            "paid_amount",
            "party_name as customer_name",
            "received_amount",
            "posting_date",
            "unallocated_amount",
            "mode_of_payment",
            "paid_from_account_currency as currency",
        ],
        order_by="posting_date asc",
    )
    return unallocated_payment


@frappe.whitelist()
def process_pos_payment(payload):
    data = json.loads(payload)
    data = frappe._dict(data)
    if not data.pos_profile.get("posa_use_pos_awesome_payments"):
        frappe.throw(
            _("POS Awesome Payments is not enabled for this POS Profile"))

    # validate data
    if not data.customer:
        frappe.throw(_("Customer is required"))
    if not data.company:
        frappe.throw(_("Company is required"))
    if not data.currency:
        frappe.throw(_("Currency is required"))
    if not data.pos_profile_name:
        frappe.throw(_("POS Profile is required"))
    if not data.pos_opening_shift_name:
        frappe.throw(_("POS Opening Shift is required"))

    company = data.company
    currency = data.currency
    customer = data.customer
    pos_opening_shift_name = data.pos_opening_shift_name
    allow_make_new_payments = data.pos_profile.get(
        "posa_allow_make_new_payments")
    allow_reconcile_payments = data.pos_profile.get(
        "posa_allow_reconcile_payments")
    allow_mpesa_reconcile_payments = data.pos_profile.get(
        "posa_allow_mpesa_reconcile_payments"
    )
    today = nowdate()

    # ------------------------------------------------------------------
    # PRE-VALIDACIÓN (defensiva): comprobar que las facturas seleccionadas
    # están realmente pendientes según el libro de pagos (PLE/GL Entry).
    # Sin este chequeo, si una factura tiene `outstanding_amount` cacheado
    # pero PLE la considera saldada, ERPNext `validate_allocation()` revienta
    # con `TypeError: float - NoneType` y DEJA HUÉRFANOS los Payment Entries
    # ya enviados (submit=1 hace commit interno).
    # Por eso se valida ANTES de crear nada.
    # ------------------------------------------------------------------
    if data.get("selected_invoices"):
        # Normalizar selected_invoices: a veces el frontend manda solo nombres
        _normalized_invoices = []
        for _inv in data.selected_invoices:
            if isinstance(_inv, str):
                _inv_data = frappe.db.get_value(
                    "Sales Invoice",
                    _inv,
                    ["name", "posting_date", "grand_total",
                        "outstanding_amount", "currency"],
                    as_dict=True,
                )
                if _inv_data:
                    _normalized_invoices.append(_inv_data)
            elif _inv:
                _normalized_invoices.append(_inv)
        data.selected_invoices = _normalized_invoices

        if data.selected_invoices:
            _preview_recon = frappe.new_doc("Payment Reconciliation")
            _preview_recon.party_type = "Customer"
            _preview_recon.party = customer
            _preview_recon.company = company
            _preview_recon.receivable_payable_account = get_party_account(
                "Customer", customer, company
            )
            try:
                _preview_recon.get_unreconciled_entries()
            except Exception:
                # Si la pre-consulta falla por cualquier motivo, dejamos
                # que el flujo continúe y rompa más adelante con su error
                # original; no queremos enmascarar bugs distintos.
                _preview_recon = None

            if _preview_recon is not None:
                _valid_invoice_names = {
                    inv.invoice_number
                    for inv in (_preview_recon.get("invoices") or [])
                }
                _skipped = [
                    inv.get("name")
                    for inv in data.selected_invoices
                    if inv.get("name") not in _valid_invoice_names
                ]
                if _skipped:
                    frappe.log_error(
                        message=(
                            "Facturas seleccionadas que NO aparecen como pendientes "
                            "en PLE/GL para el cliente {0}: {1}.\n"
                            "Probablemente su `outstanding_amount` está desactualizado. "
                            "Ejecute baygroup.controllers.refresh_si_outstanding.apply "
                            "para reconciliar el cacheado con GL."
                        ).format(customer, _skipped),
                        title="POS Reconcile Skipped Invoices",
                    )
                    frappe.throw(
                        _(
                            "Las siguientes facturas no aparecen como pendientes "
                            "según el libro de pagos (PLE/GL): {0}.\n"
                            "Su importe pendiente está desactualizado. "
                            "No se ha creado ningún cobro. "
                            "Avise al administrador para ejecutar el script "
                            "refresh_si_outstanding antes de reintentar."
                        ).format(", ".join(_skipped))
                    )

    new_payments_entry = []
    all_payments_entry = []
    errors = []
    reconcile_doc = None

    # first process mpesa payments
    if (
        allow_mpesa_reconcile_payments
        and len(data.selected_mpesa_payments) > 0
        and data.total_selected_mpesa_payments > 0
    ):
        for mpesa_payment in data.selected_mpesa_payments:
            try:
                new_mpesa_payment = submit_mpesa_payment(
                    mpesa_payment.get("name"), customer
                )
                new_payments_entry.append(new_mpesa_payment)
                all_payments_entry.append(new_mpesa_payment)
            except Exception as e:
                # Log detailed error for debugging
                import traceback
                error_msg = f"Error submitting mpesa payment: {str(e)}\n{traceback.format_exc()}"
                frappe.log_error(error_msg, "POS MPesa Payment Submission Error")
                errors.append(str(e))

    # then process the new payments
    if (
        allow_make_new_payments
        and len(data.payment_methods) > 0
        and data.total_payment_methods > 0
    ):
        for payment_method in data.payment_methods:
            try:
                if not payment_method.get("amount"):
                    continue
                new_payment_entry = create_payment_entry(
                    company=company,
                    customer=customer,
                    currency=currency,
                    amount=flt(payment_method.get("amount")),
                    mode_of_payment=payment_method.get("mode_of_payment"),
                    posting_date=today,
                    reference_no=pos_opening_shift_name,
                    reference_date=today,
                    cost_center=data.pos_profile.get("cost_center"),
                    submit=1,
                )
                new_payments_entry.append(new_payment_entry)
                all_payments_entry.append(new_payment_entry)
            except Exception as e:
                # Log detailed error for debugging
                import traceback
                error_msg = f"Error creating payment entry: {str(e)}\n{traceback.format_exc()}"
                frappe.log_error(error_msg, "POS Payment Entry Creation Error")
                errors.append(str(e))

    # DEBUG: Log what we received from frontend
    # COMMENTED OUT: Este log de debug ya no es relevante - fue solucionado en producción
    # frappe.log_error(
    #     f"Reconciliation check:\n"
    #     f"selected_invoices: {data.get('selected_invoices', 'NOT PROVIDED')}\n"
    #     f"total_selected_invoices: {data.get('total_selected_invoices', 'NOT PROVIDED')}\n"
    #     f"len(selected_invoices): {len(data.get('selected_invoices', []))}\n"
    #     f"all_payments_entry count: {len(all_payments_entry)}\n"
    #     f"new_payments_entry count: {len(new_payments_entry)}",
    #     "POS Reconciliation Pre-Check"
    # )

    # then then reconcile the new payments and the unallocated payments with the outstanding invoices
    # FIX: Don't validate total_selected_invoices because v-data-table returns strings, not objects
    # The frontend computed property fails to calculate the total, so we just check if there are invoices
    if len(data.selected_invoices) > 0:
        # FIX: Frontend sends invoice names as strings, but we need full objects
        # Convert string names to invoice objects if necessary
        processed_invoices = []
        for invoice in data.selected_invoices:
            if isinstance(invoice, str):
                # It's just a name, fetch the full invoice data without permission checks
                invoice_data = frappe.db.get_value(
                    "Sales Invoice",
                    invoice,
                    ["name", "posting_date", "grand_total", "outstanding_amount", "currency"],
                    as_dict=True
                )
                if invoice_data:
                    processed_invoices.append(invoice_data)
            else:
                # It's already an object/dict
                processed_invoices.append(invoice)
        
        data.selected_invoices = processed_invoices
        
        # DEBUG: Log conversion results
        # COMMENTED OUT: Este log de debug ya no es relevante - fue solucionado en producción
        # frappe.log_error(
        #     f"Converted {len(processed_invoices)} invoices: {[inv.get('name') for inv in processed_invoices]}",
        #     "POS Payment Reconciliation Debug"
        # )
    
    # FIX: Don't validate total_selected_invoices (frontend sends 0)
    if len(data.selected_invoices) > 0:
        if (
            allow_reconcile_payments
            and len(data.selected_payments) > 0
            and data.total_selected_payments > 0
        ):
            # add the unallocated payments to the all payments entry
            for selected_payment in data.selected_payments:
                all_payments_entry.append(selected_payment)

        if len(all_payments_entry) > 0:
            # sort the all payments entry by posting date
            all_payments_entry = sorted(
                all_payments_entry,
                key=lambda k: getdate(str(k.get("posting_date"))),
                reverse=True,
            )
            all_invoices_list = sorted(
                data.selected_invoices,
                key=lambda k: getdate(k.get("posting_date")),
                reverse=True,
            )
            reconcile_doc = frappe.new_doc("Payment Reconciliation")
            reconcile_doc.party_type = "Customer"
            reconcile_doc.party = customer
            reconcile_doc.company = company
            reconcile_doc.receivable_payable_account = get_party_account(
                "Customer", customer, company
            )
            reconcile_doc.get_unreconciled_entries()
            args = {
                "invoices": [],
                "payments": [],
            }
            for invoice in all_invoices_list:
                args["invoices"].append(
                    {
                        "invoice_type": "Sales Invoice",
                        "invoice_number": invoice.get("name"),
                        "invoice_date": invoice.get("posting_date"),
                        "amount": invoice.get("grand_total"),
                        "outstanding_amount": invoice.get("outstanding_amount"),
                        "currency": invoice.get("currency"),
                        "exchange_rate": 0,
                    }
                )
            for payment in all_payments_entry:
                args["payments"].append(
                    {
                        "reference_type": "Payment Entry",
                        "reference_name": payment.get("name"),
                        "posting_date": payment.get("posting_date"),
                        "amount": payment.get("unallocated_amount"),
                        "unallocated_amount": payment.get("unallocated_amount"),
                        "difference_amount": 0,
                        "currency": payment.get("currency"),
                        "exchange_rate": 0,
                    }
                )
            
            # DEBUG: Log reconciliation data
            # COMMENTED OUT: Este log de debug ya no es relevante - fue solucionado en producción
            # frappe.log_error(
            #     f"Reconciliation attempt:\n"
            #     f"Invoices ({len(args['invoices'])}): {[inv['invoice_number'] for inv in args['invoices']]}\n"
            #     f"Payments ({len(args['payments'])}): {[pay['reference_name'] for pay in args['payments']]}\n"
            #     f"Payment amounts: {[pay['unallocated_amount'] for pay in args['payments']]}",
            #     "POS Payment Reconciliation Debug"
            # )
            
            # The POS user may lack read permission on the invoices; the payment is already committed.
            original_ignore_permissions = frappe.flags.ignore_permissions
            frappe.flags.ignore_permissions = True
            frappe.db.savepoint("pos_payment_reconcile")
            try:
                reconcile_doc.allocate_entries(args)
                reconcile_doc.reconcile()
            except Exception as e:
                import traceback
                frappe.db.rollback(save_point="pos_payment_reconcile")
                frappe.log_error(
                    f"Error reconciling payments for {customer}: {str(e)}\n{traceback.format_exc()}",
                    "POS Payment Reconciliation Error",
                )
                errors.append(
                    _("Cobro creado pero no asignado a las facturas: {0}").format(str(e))
                )
            finally:
                frappe.flags.ignore_permissions = original_ignore_permissions

            if len(data.selected_invoices) > 0:
                for new_payment in new_payments_entry:
                    if not frappe.db.exists(
                        "Payment Entry Reference", {"parent": new_payment.get("name")}
                    ):
                        errors.append(
                            _(
                                "El cobro {0} no tiene facturas asignadas. Revisar en Conciliación de Pagos."
                            ).format(new_payment.get("name"))
                        )

    # then show the results
    msg = ""
    if len(new_payments_entry) > 0:
        msg += "<h4>New Payments</h4>"
        msg += "<table class='table table-bordered'>"
        msg += "<thead><tr><th>Payment Entry</th><th>Amount</th></tr></thead>"
        msg += "<tbody>"
        for payment_entry in new_payments_entry:
            msg += "<tr><td>{0}</td><td>{1}</td></tr>".format(
                payment_entry.get("name"), payment_entry.get(
                    "unallocated_amount")
            )
        msg += "</tbody>"
        msg += "</table>"
    if len(all_payments_entry) > 0 and len(data.selected_invoices) > 0:
        msg += "<h4>Reconciled Payments</h4>"
        msg += "<table class='table table-bordered'>"
        msg += "<thead><tr><th>Payment Entry</th><th>Amount</th></tr></thead>"
        msg += "<tbody>"
        for payment_entry in all_payments_entry:
            msg += "<tr><td>{0}</td><td>{1}</td></tr>".format(
                payment_entry.get("name"), payment_entry.get(
                    "unallocated_amount")
            )
        msg += "</tbody>"
        msg += "</table>"
    # FIX: Don't validate total_selected_invoices (frontend sends 0)
    if len(data.selected_invoices) > 0:
        msg += "<h4>Reconciled Invoices</h4>"
        msg += "<table class='table table-bordered'>"
        msg += "<thead><tr><th>Invoice</th><th>Amount</th></tr></thead>"
        msg += "<tbody>"
        for invoice in data.selected_invoices:
            msg += "<tr><td>{0}</td><td>{1}</td></tr>".format(
                invoice.get("name"), invoice.get("outstanding_amount")
            )
        msg += "</tbody>"
        msg += "</table>"
    if len(errors) > 0:
        msg += "<h4>Errors</h4>"
        msg += "<table class='table table-bordered'>"
        msg += "<thead><tr><th>Error</th></tr></thead>"
        msg += "<tbody>"
        for error in errors:
            msg += "<tr><td>{0}</td></tr>".format(error)
        msg += "</tbody>"
        msg += "</table>"
    if len(msg) > 0:
        frappe.msgprint(msg)

    return {
        "new_payments_entry": new_payments_entry,
        "all_payments_entry": all_payments_entry,
        "errors": errors,
        "reconcile_doc": reconcile_doc,
    }


@frappe.whitelist()
def get_available_pos_profiles(company, currency):
    pos_profiles_list = frappe.get_list(
        "POS Profile",
        filters={"disabled": 0, "company": company, "currency": currency},
        page_length=1000,
        pluck="name",
    )
    return pos_profiles_list
