/** @odoo-module **/

import { Component, onMounted, onPatched, onWillStart, onWillUnmount, useRef, useState } from "@odoo/owl";
import { loadJS } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { sprintf } from "@web/core/utils/strings";
import { deserializeDateTime } from "@web/core/l10n/dates";

const COLORS = { success: "#0e9f8e", failed: "#d64545", pending: "#3b6fd8" };

export class IctDashboard extends Component {
    setup() {
        this.orm = useService("orm");
        this.action = useService("action");
        this.user = useService("user");
        this.chartRef = useRef("trendChart");
        this.chart = null;
        this.periods = [
            { key: "24h", label: _t("Last 24 hours") },
            { key: "7d", label: _t("Last 7 days") },
            { key: "30d", label: _t("Last 30 days") },
        ];
        this.state = useState({ period: "24h", integrationId: false, data: null, loading: true, error: false,
                                isOperator: false, isManager: false });

        onWillStart(async () => {
            // Odoo 16 ships Chart.js 2 as a plain library (no web.chartjs_lib bundle).
            const [, isOperator, isManager] = await Promise.all([
                loadJS("/web/static/lib/Chart/Chart.js"),
                this.user.hasGroup("vax_ict_core.group_ict_operator"),
                this.user.hasGroup("vax_ict_core.group_ict_manager"),
            ]);
            Object.assign(this.state, { isOperator, isManager });
            await this.load();
        });
        onMounted(() => this.renderChart());
        onPatched(() => this.renderChart());
        onWillUnmount(() => this.chart?.destroy());
    }

    async load() {
        this.state.loading = true;
        this.state.error = false;
        try {
            this.state.data = await this.orm.call("ict.dashboard", "get_dashboard_data", [], {
                period: this.state.period,
                integration_id: this.state.integrationId || false,
            });
        } catch (e) {
            this.state.error = e.data?.message || e.message || _t("The dashboard could not be loaded.");
        }
        this.state.loading = false;
    }

    async setPeriod(ev) {
        this.state.period = ev.target.value;
        await this.load();
    }

    async setIntegration(ev) {
        this.state.integrationId = parseInt(ev.target.value) || false;
        await this.load();
    }

    // ------------------------------------------------------------------
    // Formatting
    // ------------------------------------------------------------------
    fmt(n) {
        return (Number(n) || 0).toLocaleString();
    }

    ago(value) {
        if (!value) {
            return _t("never");
        }
        const minutes = Math.round((Date.now() - deserializeDateTime(value).toMillis()) / 60000);
        if (minutes < 1) {
            return _t("just now");
        }
        if (minutes < 60) {
            return sprintf(_t("%s min ago"), minutes);
        }
        if (minutes < 60 * 48) {
            return sprintf(_t("%s h ago"), Math.round(minutes / 60));
        }
        return sprintf(_t("%s days ago"), Math.round(minutes / 1440));
    }

    healthLabel(h) {
        return { healthy: _t("Healthy"), degraded: _t("Degraded"), down: _t("Down"), unknown: _t("Unknown") }[h] || h;
    }

    get periodLabel() {
        return this.periods.find((p) => p.key === this.state.period).label;
    }

    // ------------------------------------------------------------------
    // Chart
    // ------------------------------------------------------------------
    renderChart() {
        const data = this.state.data;
        const canvas = this.chartRef.el;
        if (!canvas || !data || data.empty) {
            this.chart?.destroy();
            this.chart = null;
            return;
        }
        const trend = data.trend;
        const config = {
            type: "bar",
            data: {
                labels: trend.labels,
                datasets: [
                    { label: _t("Success"), data: trend.success, backgroundColor: COLORS.success },
                    { label: _t("Failed"), data: trend.failed, backgroundColor: COLORS.failed },
                    { label: _t("Pending"), data: trend.pending, backgroundColor: COLORS.pending },
                ],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                // Chart.js 2 options (Odoo 16)
                legend: { position: "bottom", labels: { boxWidth: 10 } },
                scales: {
                    xAxes: [{ stacked: true, gridLines: { display: false }, ticks: { maxTicksLimit: 12 } }],
                    yAxes: [{ stacked: true, ticks: { beginAtZero: true, precision: 0 } }],
                },
            },
        };
        if (this.chart && this.chart.canvas === canvas) {
            this.chart.data = config.data;
            this.chart.update();
        } else {
            this.chart?.destroy();
            this.chart = new Chart(canvas, config);
        }
    }

    // ------------------------------------------------------------------
    // Navigation: every KPI opens the matching filtered list
    // ------------------------------------------------------------------
    scopeDomain() {
        return this.state.integrationId ? [["integration_id", "=", this.state.integrationId]] : [];
    }

    sinceDomain(field) {
        const hours = { "24h": 24, "7d": 24 * 7, "30d": 24 * 30 }[this.state.period];
        const since = new Date(Date.now() - hours * 3600 * 1000).toISOString().slice(0, 19).replace("T", " ");
        return [[field, ">=", since]];
    }

    openList(resModel, name, domain = [], views = [[false, "list"], [false, "form"]]) {
        this.action.doAction({
            type: "ir.actions.act_window",
            name,
            res_model: resModel,
            views,
            domain: [...this.scopeDomain(), ...domain],
        });
    }

    openRecord(resModel, resId) {
        this.action.doAction({ type: "ir.actions.act_window", res_model: resModel, res_id: resId,
                               views: [[false, "form"]] });
    }

    openXmlId(xmlId) {
        this.action.doAction(xmlId);
    }

    openTransactions(statuses, label) {
        const domain = [...this.sinceDomain("create_date")];
        if (statuses) {
            domain.push(["status", "in", statuses]);
        }
        this.openList("ict.transaction", label, domain);
    }

    openEvents(states, label) {
        const domain = [...this.sinceDomain("received_at")];
        if (states) {
            domain.push(["state", "in", states]);
        }
        this.openList("ict.event", label, domain);
    }

    async retry(txId) {
        const action = await this.orm.call("ict.transaction", "action_retry", [[txId]]);
        await this.action.doAction(action, { onClose: () => this.load() });
    }

    async newReconciliation() {
        this.action.doAction({
            type: "ir.actions.act_window",
            res_model: "ict.reconciliation",
            views: [[false, "form"]],
            context: this.state.integrationId ? { default_integration_id: this.state.integrationId } : {},
        });
    }
}

IctDashboard.template = "vax_ict_core.IctDashboard";
IctDashboard.props = ["*"];

registry.category("actions").add("vax_ict_dashboard", IctDashboard);
