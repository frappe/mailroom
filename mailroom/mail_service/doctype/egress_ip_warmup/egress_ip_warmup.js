// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on("Egress IP Warmup", {
	refresh(frm) {
		const actions = { Warming: ["Pause", "pause"], Paused: ["Resume", "resume"] };
		const action = !frm.is_new() && actions[frm.doc.status];
		if (action) {
			frm.add_custom_button(__(action[0]), () =>
				frm.call(action[1]).then(() => frm.reload_doc()),
			);
		}
	},
});
