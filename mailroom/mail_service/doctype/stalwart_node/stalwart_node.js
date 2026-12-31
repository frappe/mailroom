// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on('Stalwart Node', {
	setup(frm) {
		// An external cluster's servers are not Mailroom's, so it is not offered.
		frm.set_query('cluster', () => ({ filters: { cluster_type: ['!=', 'External'] } }))
	},

	refresh(frm) {
		if (frm.doc.__islocal) return

		frm.add_custom_button(__('Verify SSH'), () => frm.events.call(frm, 'verify_ssh', __('Connecting...')), __('Actions'))
		if (frm.doc.ssh_host_keys) {
			frm.add_custom_button(
				__('Reset SSH Host Keys'),
				() =>
					frappe.confirm(
						__('Forget the recorded host keys of {0}? Only do this when the server was reinstalled; the next Verify SSH trusts whatever server answers at {1}.', [frm.doc.hostname, frm.doc.ipv4_address]),
						() => frm.events.call(frm, 'reset_ssh_host_keys', __('Resetting...')),
					),
				__('Actions'),
			)
		}

		if (['Pending', 'Failed'].includes(frm.doc.status)) {
			frm.add_custom_button(__('Provision'), () => frm.events.call(frm, 'provision', __('Queueing provisioning...')), __('Actions'))
		}
		if (['Provisioned', 'Active', 'Draining'].includes(frm.doc.status)) {
			// Idempotent: re-applies a changed plan or environment and restarts Stalwart.
			frm.add_custom_button(
				__('Re-provision'),
				() =>
					frappe.confirm(__('Run the provisioning playbook again? Stalwart restarts on the node.'), () =>
						frm.events.call(frm, 'provision', __('Queueing provisioning...')),
					),
				__('Actions'),
			)
		}
		if (frm.doc.status === 'Provisioned') {
			frm.add_custom_button(__('Check Health'), () => frm.events.call(frm, 'check_health', __('Checking...')), __('Actions'))
		}
		if (frm.doc.status === 'Active') {
			frm.add_custom_button(__('Drain'), () => frm.events.call(frm, 'drain', __('Removing from ingress DNS...')), __('Actions'))
			frm.add_custom_button(__('Upgrade'), () => frm.events.call(frm, 'upgrade', __('Queueing upgrade...')), __('Actions'))
		}
		if (['Provisioned', 'Active', 'Draining'].includes(frm.doc.status)) {
			frm.add_custom_button(
				__('Restart'),
				() =>
					frappe.confirm(__('Restart Stalwart on {0}? Its connections drop until it is back.', [frm.doc.hostname]), () =>
						frm.events.call(frm, 'restart', __('Queueing the restart...')),
					),
				__('Actions'),
			)
			frm.add_custom_button(__('Install Mailroom Token'), () => frm.events.call(frm, 'install_mailroom_token', __('Queueing the token install...')), __('Actions'))
			frm.add_custom_button(
				__('Rotate Mailroom Token'),
				() =>
					frappe.confirm(__('Replace the Mailroom secret of {0}? A job writes it to the node and restarts Stalwart.', [frm.doc.hostname]), () =>
						frm.events.call(frm, 'rotate_mailroom_token', __('Queueing...')),
					),
				__('Actions'),
			)
			frm.add_custom_button(
				__('Install Outbound Scanner'),
				() => frm.events.call(frm, 'install_outbound_scanner', __('Queueing the scanner install...')),
				__('Actions'),
			)
			frm.add_custom_button(
				__('Install IP Blocklist'),
				() => frm.events.call(frm, 'install_ip_blocklist', __('Queueing the IP blocklist install...')),
				__('Actions'),
			)
		}
		if (frm.doc.status === 'Draining') {
			frm.add_custom_button(__('Restore'), () => frm.events.call(frm, 'restore', __('Adding to ingress DNS...')), __('Actions'))
		}
		frm.add_custom_button(__('Verify PTR'), () => frm.events.call(frm, 'verify_ptr', __('Resolving...')), __('Actions'))

		if (!frm.doc.ssh_verified) {
			frm.dashboard.add_comment(
				__("Add the cluster's SSH public key to this VPS, then run Verify SSH."),
				'yellow',
				true,
			)
		}
		const cluster_version = (frm.doc.__onload || {}).cluster_stalwart_version
		if (cluster_version) {
			frm.dashboard.add_comment(
				__('This node runs Stalwart {0}, older than {1} set on its cluster. Run Upgrade.', [
					frappe.utils.escape_html(frm.doc.installed_version),
					frappe.utils.escape_html(cluster_version),
				]),
				'orange',
				true,
			)
		}
		if (['Provisioned', 'Active', 'Draining'].includes(frm.doc.status)) frm.events.show_telemetry_status(frm)
	},

	show_telemetry_status(frm) {
		// One indicator per kind of telemetry; the server decides the state and the color.
		frappe.xcall('mailroom.mail_telemetry.status.get_server_status', { doctype: frm.doctype, name: frm.doc.name }).then((status) => {
			for (const item of status.indicators) frm.dashboard.add_indicator(frappe.utils.escape_html(item.text), item.color)
		})
	},

	call(frm, method, freeze_message) {
		frappe.call({
			doc: frm.doc,
			method,
			freeze: true,
			freeze_message,
			callback: (r) => {
				if (!r.exc) frm.reload_doc()
			},
		})
	},
})
