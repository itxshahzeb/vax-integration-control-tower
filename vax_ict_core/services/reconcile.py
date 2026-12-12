"""Connector-agnostic matching engine.

Input records are plain dicts produced by the connector services:

* ``key``: primary match key (provider object ID)
* ``secondary_key``: optional fallback key (order number, payment reference)
* ``amount``, ``currency``, ``status``: compared values; connectors normalize
  provider statuses to the same vocabulary as their Odoo side
* ``values``: other fields; those listed in ``compare_fields`` are compared
* Odoo records also carry ``odoo_model`` and ``odoo_res_id``

Matching rules, in order: exact primary key, then secondary key on what is
left. Records sharing a key on one side are reported as duplicates.
"""
from collections import defaultdict

MATCHED = 'matched'
MISSING_IN_ODOO = 'missing_in_odoo'
MISSING_IN_PROVIDER = 'missing_in_provider'
DUPLICATE = 'duplicate'
AMOUNT_MISMATCH = 'amount_mismatch'
CURRENCY_MISMATCH = 'currency_mismatch'
STATUS_MISMATCH = 'status_mismatch'
FIELD_MISMATCH = 'field_mismatch'

DISCREPANCY_TYPES = [
    (MATCHED, "Matched"),
    (MISSING_IN_ODOO, "Missing in Odoo"),
    (MISSING_IN_PROVIDER, "Missing in provider"),
    (DUPLICATE, "Duplicate"),
    (AMOUNT_MISMATCH, "Amount mismatch"),
    (CURRENCY_MISMATCH, "Currency mismatch"),
    (STATUS_MISMATCH, "Status mismatch"),
    (FIELD_MISMATCH, "Field mismatch"),
]


def _norm(value):
    if isinstance(value, str):
        return value.strip().lower()
    return value


def _group(records, key):
    groups = defaultdict(list)
    for rec in records:
        if rec.get(key):
            groups[str(rec[key])].append(rec)
    return groups


def compare_pair(ext, odoo, compare_fields=(), tolerance=0.005):
    """Return (type, differences, difference_amount) for two records with the same key."""
    differences = []
    if _norm(ext.get('currency')) != _norm(odoo.get('currency')):
        differences.append(('currency', ext.get('currency'), odoo.get('currency')))
    diff_amount = round((ext.get('amount') or 0.0) - (odoo.get('amount') or 0.0), 6)
    if abs(diff_amount) > tolerance:
        differences.append(('amount', ext.get('amount'), odoo.get('amount')))
    if ext.get('status') is not None and _norm(ext.get('status')) != _norm(odoo.get('status')):
        differences.append(('status', ext.get('status'), odoo.get('status')))
    for field in compare_fields:
        a = (ext.get('values') or {}).get(field)
        b = (odoo.get('values') or {}).get(field)
        if _norm(a) != _norm(b):
            differences.append((field, a, b))
    kinds = [d[0] for d in differences]
    if 'currency' in kinds:
        kind = CURRENCY_MISMATCH
    elif 'amount' in kinds:
        kind = AMOUNT_MISMATCH
    elif 'status' in kinds:
        kind = STATUS_MISMATCH
    elif differences:
        kind = FIELD_MISMATCH
    else:
        kind = MATCHED
    return kind, differences, diff_amount if 'currency' not in kinds else 0.0


def reconcile(external, odoo, compare_fields=(), tolerance=0.005):
    """Return a list of result dicts: type, external, odoo, differences, difference_amount."""
    results = []
    ext_by_key = _group(external, 'key')
    odoo_by_key = _group(odoo, 'key')

    def take_duplicates(groups, side):
        for recs in groups.values():
            for extra in recs[1:]:
                results.append({
                    'type': DUPLICATE,
                    'external': extra if side == 'external' else None,
                    'odoo': extra if side == 'odoo' else None,
                    'differences': [('key', extra.get('key'), 'appears more than once')],
                    'difference_amount': 0.0,
                })
            del recs[1:]

    take_duplicates(ext_by_key, 'external')
    take_duplicates(odoo_by_key, 'odoo')

    unmatched_ext = [r for r in external if not r.get('key')]
    unmatched_odoo = dict(odoo_by_key)
    for key, (ext,) in ext_by_key.items():
        match = unmatched_odoo.pop(key, None)
        if match:
            results.append(_result(ext, match[0], compare_fields, tolerance))
        else:
            unmatched_ext.append(ext)
    # records without a primary key on the Odoo side can only match on the secondary key
    remaining_odoo = [recs[0] for recs in unmatched_odoo.values()] + [r for r in odoo if not r.get('key')]

    odoo_by_secondary = _group(remaining_odoo, 'secondary_key')
    for ext in unmatched_ext:
        candidates = odoo_by_secondary.get(str(ext.get('secondary_key'))) if ext.get('secondary_key') else None
        if candidates:
            match = candidates.pop(0)
            remaining_odoo.remove(match)
            results.append(_result(ext, match, compare_fields, tolerance))
        else:
            results.append({'type': MISSING_IN_ODOO, 'external': ext, 'odoo': None, 'differences': [],
                            'difference_amount': ext.get('amount') or 0.0})
    for rec in remaining_odoo:
        results.append({'type': MISSING_IN_PROVIDER, 'external': None, 'odoo': rec, 'differences': [],
                        'difference_amount': -(rec.get('amount') or 0.0)})
    return results


def _result(ext, odoo, compare_fields, tolerance):
    kind, differences, diff_amount = compare_pair(ext, odoo, compare_fields, tolerance)
    return {'type': kind, 'external': ext, 'odoo': odoo, 'differences': differences,
            'difference_amount': diff_amount}
