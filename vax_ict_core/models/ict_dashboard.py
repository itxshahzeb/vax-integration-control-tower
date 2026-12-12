from datetime import timedelta

from odoo import api, fields, models

PERIODS = {'24h': timedelta(hours=24), '7d': timedelta(days=7), '30d': timedelta(days=30)}


class IctDashboard(models.AbstractModel):
    """Numbers for the OWL dashboard. Runs as the current user, so record rules
    limit everything to the companies selected in the company switcher."""
    _name = 'ict.dashboard'
    _description = "Integration Control Tower dashboard"

    @api.model
    def get_dashboard_data(self, period='24h', integration_id=None):
        period = period if period in PERIODS else '24h'
        now = fields.Datetime.now()
        since = now - PERIODS[period]
        scope = [('integration_id', '=', integration_id)] if integration_id else []

        Integration = self.env['ict.integration']
        Event = self.env['ict.event']
        Tx = self.env['ict.transaction']
        Job = self.env['ict.retry.job']
        Incident = self.env['ict.incident']
        Run = self.env['ict.reconciliation']
        Line = self.env['ict.reconciliation.line']

        all_integrations = Integration.search([])
        integrations = all_integrations.filtered(lambda i: i.id == integration_id) if integration_id else all_integrations
        live = integrations.filtered(lambda i: i.state in ('active', 'error'))

        ev_domain = scope + [('received_at', '>=', since)]
        ev_states = {g['state']: g['__count'] for g in Event._read_group(ev_domain, ['state'], ['state'], lazy=False)}
        duplicates = Event._read_group(ev_domain, ['duplicate_count:sum'], [])[0]['duplicate_count']

        tx_domain = scope + [('create_date', '>=', since)]
        tx_status = {g['status']: g['__count'] for g in Tx._read_group(tx_domain, ['status'], ['status'], lazy=False)}
        avg_ms = Tx._read_group(tx_domain + [('status', '=', 'success')], ['duration_ms:avg'], [])[0]['duration_ms']
        total_tx = sum(tx_status.values())
        failed_tx = tx_status.get('failed', 0) + tx_status.get('dead', 0)

        pending_jobs = Job.search(scope + [('state', '=', 'pending')], order='scheduled_at asc')
        oldest = Job.search(scope + [('state', '=', 'pending'), ('scheduled_at', '<=', now)],
                            order='scheduled_at asc', limit=1)

        open_incidents = Incident.search(scope + [('is_open', '=', True)])
        mttr = Incident._read_group(scope + [('resolved_at', '>=', since)], ['resolution_hours:avg'],
                                    [])[0]['resolution_hours']

        return {
            'period': period,
            'empty': not all_integrations,
            'now': fields.Datetime.to_string(now),
            'integrations': [{'id': i.id, 'name': i.name} for i in all_integrations],
            'kpis': {
                'connectors_total': len(live),
                'connectors_healthy': len(live.filtered(lambda i: i.health == 'healthy')),
                'events': sum(ev_states.values()),
                'events_processed': ev_states.get('processed', 0),
                'events_failed': ev_states.get('failed', 0) + ev_states.get('dead', 0),
                'events_duplicate': duplicates or 0,
                'events_rejected': sum(integrations.mapped('webhook_rejected_count')),
                'transactions': total_tx,
                'tx_success': tx_status.get('success', 0),
                'tx_failed': failed_tx,
                'tx_dead': tx_status.get('dead', 0),
                'tx_pending': tx_status.get('pending', 0) + tx_status.get('running', 0),
                'success_rate': round(100.0 * tx_status.get('success', 0) / total_tx, 1) if total_tx else None,
                'avg_ms': int(avg_ms or 0),
                'queue_depth': len(pending_jobs),
                'oldest_pending_minutes': int((now - oldest.scheduled_at).total_seconds() // 60) if oldest else 0,
                'awaiting_approval': Job.search_count(scope + [('state', '=', 'awaiting_approval')]),
                'open_incidents': len(open_incidents),
                'critical_incidents': len(open_incidents.filtered(lambda i: i.severity in ('high', 'critical'))),
                'open_discrepancies': Line.search_count(scope + [('state', '=', 'open')]),
                'mttr_hours': round(mttr, 1) if mttr else None,
            },
            'trend': self._trend(Tx, tx_domain, period, since, now),
            'health': [{
                'id': i.id, 'name': i.name, 'connector': i.connector_id.name, 'health': i.health,
                'state': i.state, 'environment': i.environment, 'message': i.health_message or '',
                'last_success_at': fields.Datetime.to_string(i.last_success_at) if i.last_success_at else False,
                'last_webhook_at': fields.Datetime.to_string(i.last_webhook_at) if i.last_webhook_at else False,
                'error_rate': i.error_rate_24h,
            } for i in integrations],
            'failures': [{
                'id': t.id, 'name': t.name, 'connector': t.integration_id.name, 'status': t.status,
                'category': dict(t._fields['error_category'].selection).get(t.error_category, ''),
                'message': (t.safe_error_message or '')[:140], 'retry': t.is_retry_eligible,
                'date': fields.Datetime.to_string(t.last_attempt_at or t.create_date),
            } for t in Tx.search(scope + [('status', 'in', ('failed', 'dead'))], limit=8, order='write_date desc')],
            'reconciliations': [{
                'id': r.id, 'name': r.name, 'state': dict(r._fields['state'].selection)[r.state],
                'matched': r.matched_count,
                'differences': r.discrepancy_count, 'open': r.open_count, 'source': r.source_count,
                'date': fields.Datetime.to_string(r.finished_at or r.create_date),
            } for r in Run.search(scope, limit=5)],
            'incidents': [{
                'id': i.id, 'title': i.title, 'severity': i.severity, 'state': i.state,
                'owner': i.owner_id.name or '', 'occurrences': i.occurrence_count,
            } for i in open_incidents[:6]],
            'queue': [{
                'id': j.id, 'name': j.transaction_id.name, 'kind': dict(j._fields['kind'].selection)[j.kind],
                'attempt': j.attempt_no,
                'scheduled_at': fields.Datetime.to_string(j.scheduled_at), 'connector': j.integration_id.name,
            } for j in pending_jobs[:6]],
        }

    def _trend(self, Tx, domain, period, since, now):
        """Success / failed / pending per hour (24h) or per day."""
        if period == '24h':
            granularity, step, fmt = 'create_date:hour', timedelta(hours=1), '%H:00'
            start = since.replace(minute=0, second=0, microsecond=0)
        else:
            granularity, step, fmt = 'create_date:day', timedelta(days=1), '%d %b'
            start = since.replace(hour=0, minute=0, second=0, microsecond=0)
        buckets = []
        cursor = start
        while cursor <= now:
            buckets.append(cursor)
            cursor += step
        index = {b: n for n, b in enumerate(buckets)}
        series = {'success': [0] * len(buckets), 'failed': [0] * len(buckets), 'pending': [0] * len(buckets)}
        tz_dom = Tx.with_context(tz='UTC')
        groups = tz_dom._read_group(domain, ['status'], ['status', granularity], lazy=False)
        for group in groups:
            status, count = group['status'], group['__count']
            bucket = (group.get('__range') or {}).get(granularity)
            if not bucket:
                continue
            key = fields.Datetime.to_datetime(bucket['from'])
            n = index.get(key)
            if n is None:
                continue
            if status == 'success':
                series['success'][n] += count
            elif status in ('failed', 'dead'):
                series['failed'][n] += count
            else:
                series['pending'][n] += count
        return {'labels': [b.strftime(fmt) for b in buckets], **series}
