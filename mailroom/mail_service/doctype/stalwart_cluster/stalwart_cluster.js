// Copyright (c) 2026, Frappe Technologies Pvt. Ltd. and contributors
// For license information, please see license.txt

frappe.ui.form.on('Stalwart Cluster', {
	refresh(frm) {
		frm.trigger('set_store_queries')
		frm.trigger('add_actions')
		frm.trigger('add_indicators')
		frm.trigger('toggle_deployment_links')
	},

	is_external(frm) {
		return frm.doc.cluster_type === 'External'
	},

	set_store_queries(frm) {
		const kinds = {
			data_store: 'Data',
			blob_store: 'Blob',
			search_store: 'Search',
			in_memory_store: 'In-Memory',
		}
		for (const [field, kind] of Object.entries(kinds)) {
			frm.set_query(field, () => ({ filters: { kind } }))
		}
		frm.set_query('outbound_scan_store', () => ({ filters: { kind: 'In-Memory', type: 'Redis' } }))
		frm.set_query('default_egress_pool', () => ({ filters: { cluster: frm.doc.name } }))
	},

	add_actions(frm) {
		if (frm.doc.__islocal) return

		frm.add_custom_button(__('Preview Plan'), () => frm.trigger('preview_plan'), __('Configuration'))

		if (frm.events.is_external(frm)) {
			// Mailroom operates none of its servers: what installs, upgrades or bootstraps is left out.
			frm.add_custom_button(__('Verify Connection'), () => frm.trigger('connect'), __('Access'))
			if (frm.doc.status === 'Active') {
				frm.add_custom_button(__('Sync Config'), () => frm.trigger('sync_config'), __('Configuration'))
				frm.add_custom_button(__('Check Drift'), () => frm.trigger('check_drift'), __('Configuration'))
				frm.add_custom_button(__('Reconcile Directory'), () => frm.trigger('reconcile_directory'), __('Configuration'))
			}
			if (frappe.session.user === 'Administrator') {
				frm.add_custom_button(__('Show Admin Password'), () => frm.trigger('show_admin_password'), __('Access'))
			}
			return
		}

		if (frm.doc.status === 'Active') {
			frm.add_custom_button(__('Sync Config'), () => frm.trigger('sync_config'), __('Configuration'))
			frm.add_custom_button(__('Check Drift'), () => frm.trigger('check_drift'), __('Configuration'))
			frm.add_custom_button(__('Reconcile Directory'), () => frm.trigger('reconcile_directory'), __('Configuration'))
			frm.add_custom_button(__('Sync Stores'), () => frm.trigger('sync_stores'), __('Configuration'))
			frm.add_custom_button(__('Rotate API Key'), () => frm.trigger('rotate_api_key'), __('Access'))
			frm.add_custom_button(__('Replace DKIM Keys'), () => frm.trigger('replace_dkim_keys'), __('Access'))
			frm.add_custom_button(__('Upgrade Nodes'), () => frm.trigger('upgrade_nodes'), __('Nodes'))
			const default_version = (frm.doc.__onload || {}).default_stalwart_version
			if (default_version) {
				frm.add_custom_button(__('Upgrade to {0}', [default_version]), () => frm.trigger('upgrade_to_default_version'), __('Nodes'))
			}
			frm.add_custom_button(__('Restart Nodes'), () => frm.trigger('restart_nodes'), __('Nodes'))
			frm.add_custom_button(__('Install Mailroom Tokens'), () => frm.trigger('install_mailroom_tokens'), __('Nodes'))
			frm.add_custom_button(__('Install Outbound Scanners'), () => frm.trigger('install_outbound_scanners'), __('Nodes'))
		}
		if (frm.doc.status === 'Bootstrapping') {
			frm.add_custom_button(__('Finish Bootstrap'), () => frm.trigger('finish_bootstrap'), __('Nodes'))
		}
		if (frappe.session.user === 'Administrator') {
			frm.add_custom_button(__('Show Admin Password'), () => frm.trigger('show_admin_password'), __('Access'))
		}
	},

	add_indicators(frm) {
		if (frm.doc.__islocal) return
		const is_external = frm.events.is_external(frm)
		if (is_external) {
			frm.dashboard.add_comment(
				frm.doc.status === 'Active'
					? __('An external cluster: Mailroom manages its domains, accounts and sending limits through the management API, and leaves its servers and every other setting to their operator.')
					: __('An external cluster: click Verify Connection. It becomes Active, and takes tenants, once Mailroom has signed in to the server with the saved URL and credentials.'),
				'blue',
				true,
			)
		}
		if (frm.doc.single_node) {
			frm.dashboard.add_comment(
				__('A store is embedded (RocksDB or local files), so this cluster can only ever have one node. Use PostgreSQL or MySQL, S3 and Redis stores for a cluster that can grow.'),
				'orange',
				true,
			)
		}
		if (frm.doc.status === 'Pending' && !is_external) {
			frm.dashboard.add_comment(
				__('Add the cluster SSH public key to the first node VPS, create a Stalwart Node and provision it.'),
				'blue',
				true,
			)
		}
		if (frm.doc.status === 'Active' && !is_external) {
			frappe.xcall('mailroom.mail_telemetry.status.get_cluster_summary', { cluster: frm.doc.name }).then((summary) => {
				for (const item of summary.indicators) frm.dashboard.add_indicator(frappe.utils.escape_html(item.text), item.color)
			})
		}
		const default_version = (frm.doc.__onload || {}).default_stalwart_version
		if (default_version) {
			frm.dashboard.add_comment(
				__('This cluster is set to Stalwart {0}, older than the default {1}. Change Stalwart Version and run Upgrade Nodes.', [
					frappe.utils.escape_html(frm.doc.stalwart_version),
					frappe.utils.escape_html(default_version),
				]),
				'orange',
				true,
			)
		}
		const outdated = (frm.doc.__onload || {}).outdated_scanner_nodes || []
		if (outdated.length) {
			frm.dashboard.add_comment(
				__('The outbound scanner of {0} does not have the current settings. Run Install Outbound Scanners.', [
					outdated.map((node) => frappe.utils.escape_html(node)).join(', '),
				]),
				'orange',
				true,
			)
		}
		if (frm.doc.last_config_sync_error) {
			frm.dashboard.add_comment(
				__('The last configuration push failed: {0}. Sync Config tries again.', [
					frappe.utils.escape_html(frm.doc.last_config_sync_error),
				]),
				'red',
				true,
			)
		}
		if (frm.doc.drift_report) {
			const report = JSON.parse(frm.doc.drift_report)
			if (report.differences && report.differences.length) {
				frm.dashboard.add_comment(
					__('Configuration drift detected ({0} differences). Sync Config restores the generated state.', [
						report.differences.length,
					]),
					'orange',
					true,
				)
			}
		}
	},

	toggle_deployment_links(frm) {
		// Nodes, gateways, pools and DNS records belong to servers Mailroom operates, so an external
		// cluster's Connections leave them out. The form keeps its links from one cluster to the
		// next, so a deployed cluster gets them back.
		if (frm.doc.__islocal) return
		const is_external = frm.events.is_external(frm)
		const links = frm.dashboard.links_area.body
		for (const doctype of ['Stalwart Node', 'Egress Gateway', 'Egress IP Pool', 'DNS Record']) {
			links.find(`.document-link[data-doctype="${doctype}"]`).toggleClass('hidden', is_external)
		}
		// A group left without a link loses its title too.
		links.find('.form-link-title').each((i, title) => {
			const group = $(title).parent()
			group.toggleClass('hidden', !group.find('.document-link:not(.hidden)').length)
		})
	},

	call(frm, method, args, freeze_message, done) {
		frappe.call({
			doc: frm.doc,
			method,
			args,
			freeze: true,
			freeze_message,
			callback: (r) => {
				if (!r.exc) {
					frm.reload_doc()
					if (done) done(r.message)
				}
			},
		})
	},

	preview_plan(frm) {
		frm.events.call(frm, 'preview_plan', {}, __('Rendering plan...'), (plan) => {
			frappe.msgprint({ title: __('Cluster Plan'), message: `<pre>${frappe.utils.escape_html(plan)}</pre>`, wide: true })
		})
	},

	connect(frm) {
		frm.events.call(frm, 'connect', {}, __('Signing in to the server...'), () => {
			frappe.show_alert({ message: __('Connected: the cluster is active'), indicator: 'green' })
		})
	},

	sync_config(frm) {
		frappe.confirm(__('Push the generated configuration to the running cluster?'), () => {
			frm.events.call(frm, 'sync_config', {}, __('Syncing configuration...'), (r) => {
				frappe.show_alert({ message: __('Synced: {0} updated', [r.updated.length]), indicator: 'green' })
			})
		})
	},

	sync_stores(frm) {
		frappe.confirm(__('Write the saved blob, search and in-memory stores to the running cluster? Stalwart opens a store only when it starts, so run Restart Nodes afterwards. Nothing is copied to a store that changed, and the data store is not written.'), () => {
			frm.events.call(frm, 'sync_stores', {}, __('Writing stores...'), () => {
				frappe.show_alert({ message: __('Stores written. Restart Nodes applies them.'), indicator: 'green' })
			})
		})
	},

	check_drift(frm) {
		frm.events.call(frm, 'check_drift', {}, __('Comparing with the cluster...'))
	},

	reconcile_directory(frm) {
		frm.events.call(frm, 'reconcile_directory', {}, __('Comparing directories...'), (report) => {
			frappe.msgprint({ title: __('Directory Report'), message: `<pre>${frappe.utils.escape_html(JSON.stringify(report, null, 2))}</pre>`, wide: true })
		})
	},

	finish_bootstrap(frm) {
		frm.events.call(frm, 'finish_bootstrap', {}, __('Checking the bootstrap node...'), (done) => {
			frappe.show_alert({
				message: done ? __('Cluster is active') : __('Not ready yet; the certificate may still be pending.'),
				indicator: done ? 'green' : 'orange',
			})
		})
	},

	rotate_api_key(frm) {
		frappe.confirm(__('Mint a new Stalwart API key and revoke the current one?'), () => {
			frm.events.call(frm, 'rotate_api_key', {}, __('Rotating API key...'))
		})
	},

	replace_dkim_keys(frm) {
		frappe.confirm(__('Generate new DKIM keys for {0}? Without a DNS provider on the zone the new records must be published by hand.', [frm.doc.default_domain]), () => {
			frm.events.call(frm, 'replace_dkim_keys', {}, __('Replacing keys...'))
		})
	},

	upgrade_nodes(frm) {
		frappe.confirm(__('Upgrade every active node to {0}, one at a time?', [frm.doc.stalwart_version]), () => {
			frm.events.call(frm, 'upgrade_nodes', {}, __('Queueing upgrades...'))
		})
	},

	upgrade_to_default_version(frm) {
		const default_version = frm.doc.__onload.default_stalwart_version
		frappe.confirm(__('Set this cluster to Stalwart {0} and upgrade every active node, one at a time?', [default_version]), () => {
			frm.events.call(frm, 'upgrade_to_default_version', {}, __('Queueing upgrades...'))
		})
	},

	restart_nodes(frm) {
		frappe.confirm(__('Restart Stalwart on every provisioned, active or draining node at the same time? Their connections drop until each is back. Gateways are not restarted.'), () => {
			frm.events.call(frm, 'restart_nodes', {}, __('Queueing restarts...'), (jobs) => {
				frappe.show_alert({ message: __('Restarting {0} nodes', [jobs.length]), indicator: 'green' })
			})
		})
	},

	install_mailroom_tokens(frm) {
		frappe.confirm(__('Install the Mailroom token on every active or draining node and every active gateway? Stalwart restarts on a server whose token changed. Once all of them have it, the config is pushed, and Stalwart restarts on every server to start the metrics push while telemetry is on.'), () => {
			frm.events.call(frm, 'install_mailroom_tokens', {}, __('Queueing token installs...'))
		})
	},

	install_outbound_scanners(frm) {
		frappe.confirm(__('Install Rspamd, the outbound spam scanner, with the current settings on every running node? Once all of them have it, the config is pushed and the scan starts.'), () => {
			frm.events.call(frm, 'install_outbound_scanners', {}, __('Queueing scanner installs...'))
		})
	},

	show_admin_password(frm) {
		frm.events.call(frm, 'show_admin_password', {}, __('Fetching...'), (password) => {
			frappe.msgprint({ title: __('Admin Password'), message: `<code>${frappe.utils.escape_html(password)}</code>` })
		})
	},
})
