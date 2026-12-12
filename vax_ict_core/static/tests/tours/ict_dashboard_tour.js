/** @odoo-module **/

import tour from "web_tour.tour";

// Odoo 16 tours click a step's trigger unless the step has its own `run`:
// pure checks use an empty `run`.
tour.register("vax_ict_dashboard_tour", { test: true }, [
    { trigger: ".o_ict_dashboard .o_ict_kpis", run() {} },
    { trigger: ".o_ict_kpi:contains('Failed') .o_ict_kpi_value:contains('1')", run() {} },
    { trigger: ".o_ict_card canvas", run() {} },
    { trigger: ".o_ict_card:contains('Recent failures') b:contains('thing.created')", run() {} },
    { trigger: ".o_ict_period", run: "text 7d" },
    { trigger: ".o_ict_kpi:contains('Events received') .o_ict_kpi_value:contains('2')", run() {} },
    { trigger: ".o_ict_kpi:contains('Failed')", run: "click" },
    { trigger: ".o_list_view .o_data_row", run() {} },
    {
        trigger: ".breadcrumb .o_back_button",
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
]);

tour.register("vax_ict_dashboard_empty_tour", { test: true }, [
    { trigger: ".o_ict_dashboard .o_ict_empty:contains('No integration yet')", run() {} },
]);
