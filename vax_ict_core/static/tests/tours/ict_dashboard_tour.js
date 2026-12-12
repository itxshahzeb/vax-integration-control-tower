/** @odoo-module **/

import { registry } from "@web/core/registry";

registry.category("web_tour.tours").add("vax_ict_dashboard_tour", {
    test: true,
    steps: () => [
        { trigger: ".o_ict_dashboard .o_ict_kpis", isCheck: true },
        { trigger: ".o_ict_kpi:contains('Failed') .o_ict_kpi_value:contains('1')", isCheck: true },
        { trigger: ".o_ict_card canvas", isCheck: true },
        { trigger: ".o_ict_card:contains('Recent failures') b:contains('thing.created')", isCheck: true },
        { trigger: ".o_ict_period", run: "text 7d" },
        { trigger: ".o_ict_kpi:contains('Events received') .o_ict_kpi_value:contains('2')", isCheck: true },
        { trigger: ".o_ict_kpi:contains('Failed')", run: "click" },
        { trigger: ".o_list_view .o_data_row", isCheck: true },
        {
            trigger: ".o_breadcrumb .o_back_button, .o_breadcrumb a:first",
            run: "click",
        },
        {
            trigger: ".o_ict_scroll",
            run() {
                const el = document.querySelector(".o_ict_scroll");
                if (getComputedStyle(el).overflowY !== "auto") {
                    throw new Error("dashboard content is not scrollable");
                }
            },
        },
    ],
});

registry.category("web_tour.tours").add("vax_ict_dashboard_empty_tour", {
    test: true,
    steps: () => [
        { trigger: ".o_ict_dashboard .o_ict_empty:contains('No integration yet')", isCheck: true },
    ],
});
