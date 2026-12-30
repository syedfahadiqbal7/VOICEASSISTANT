import 'package:flutter/material.dart';

import '../services/security_workspace_service.dart';

class SecurityWorkspaceScreen extends StatefulWidget {
  const SecurityWorkspaceScreen({super.key});

  @override
  State<SecurityWorkspaceScreen> createState() => _SecurityWorkspaceScreenState();
}

class _SecurityWorkspaceScreenState extends State<SecurityWorkspaceScreen> {
  final SecurityWorkspaceService _service = SecurityWorkspaceService();
  bool _signedIn = false;
  bool _busy = false;
  String? _error;
  Map<String, dynamic>? _identity;
  List<Map<String, dynamic>> _workspaces = [];
  List<Map<String, dynamic>> _members = [];
  List<Map<String, dynamic>> _approvals = [];
  List<Map<String, dynamic>> _scans = [];
  String? _workspaceId;
  String? _activeEngagement;
  String? _activeApproval;
  Map<String, dynamic>? _activeScope;

  @override
  void initState() {
    super.initState();
    _restore();
  }

  Future<void> _restore() async {
    try {
      final signed = await _service.restoreSession();
      if (!mounted) return;
      setState(() => _signedIn = signed);
      if (signed) await _refresh();
    } catch (error) {
      if (mounted) setState(() => _error = error.toString());
    }
  }

  Future<void> _run(Future<void> Function() action) async {
    if (_busy) return;
    setState(() {
      _busy = true;
      _error = null;
    });
    try {
      await action();
    } catch (error) {
      if (mounted) setState(() => _error = error.toString());
    } finally {
      if (mounted) setState(() => _busy = false);
    }
  }

  Future<void> _signIn() => _run(() async {
        await _service.signIn();
        _signedIn = true;
        await _refresh();
        if (mounted) setState(() {});
      });

  Future<void> _signOut() => _run(() async {
        await _service.signOut();
        _signedIn = false;
        _identity = null;
        _workspaces = [];
        _members = [];
        _approvals = [];
        _scans = [];
        _workspaceId = null;
        _activeEngagement = null;
        _activeApproval = null;
        _activeScope = null;
        if (mounted) setState(() {});
      });

  Future<void> _refresh() async {
    final identity = await _service.me();
    final workspaces = await _service.workspaces();
    String? selected = _workspaceId;
    if (selected == null || !workspaces.any((w) => w['workspace_id'] == selected)) {
      selected = workspaces.isEmpty ? null : workspaces.first['workspace_id'] as String;
    }
    List<Map<String, dynamic>> members = [];
    List<Map<String, dynamic>> approvals = [];
    List<Map<String, dynamic>> scans = [];
    if (selected != null) {
      members = await _service.members(selected);
      approvals = await _service.approvals(selected);
      scans = await _service.scans(selected);
    }
    if (!mounted) return;
    setState(() {
      _identity = identity;
      _workspaces = workspaces;
      _workspaceId = selected;
      _members = members;
      _approvals = approvals;
      _scans = scans;
    });
  }

  Future<void> _selectWorkspace(String? id) async {
    if (id == null) return;
    await _run(() async {
      _workspaceId = id;
      _activeEngagement = null;
      _activeApproval = null;
      _activeScope = null;
      await _refresh();
    });
  }

  Future<void> _createWorkspace() async {
    final id = TextEditingController();
    final name = TextEditingController();
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Create security workspace'),
        content: Column(mainAxisSize: MainAxisSize.min, children: [
          TextField(controller: id, decoration: const InputDecoration(labelText: 'Workspace ID (unique)')),
          TextField(controller: name, decoration: const InputDecoration(labelText: 'Workspace name')),
        ]),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('Create')),
        ],
      ),
    );
    if (ok != true) return;
    await _run(() async {
      await _service.createWorkspace(id.text.trim(), name.text.trim());
      _workspaceId = id.text.trim();
      await _refresh();
    });
    id.dispose();
    name.dispose();
  }

  Future<void> _manageMember(Map<String, dynamic> member, String action) async {
    if (_workspaceId == null) return;
    final subject = member['subject'] as String;
    if (action == 'role') {
      final role = await showDialog<String>(
        context: context,
        builder: (ctx) => SimpleDialog(
          title: const Text('Change workspace role'),
          children: [
            for (final value in ['workspace_viewer', 'security_viewer', 'security_operator', 'security_approver'])
              SimpleDialogOption(
                onPressed: () => Navigator.pop(ctx, value),
                child: Text(value),
              ),
          ],
        ),
      );
      if (role == null) return;
      await _run(() async {
        await _service.updateMemberRole(_workspaceId!, subject, role);
        await _refresh();
      });
      return;
    }
    final confirmed = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Remove workspace member?'),
        content: Text('Remove ${member['email'] ?? subject} from this workspace?'),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('Remove')),
        ],
      ),
    );
    if (confirmed != true) return;
    await _run(() async {
      await _service.removeMember(_workspaceId!, subject);
      await _refresh();
    });
  }

  Future<void> _requestApproval() async {
    if (_workspaceId == null) return;
    final engagement = TextEditingController(text: 'eng-${DateTime.now().millisecondsSinceEpoch}');
    final reference = TextEditingController();
    final root = TextEditingController();
    final justification = TextEditingController();
    final ok = await showDialog<bool>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: const Text('Request scan authorization'),
        content: SingleChildScrollView(child: Column(mainAxisSize: MainAxisSize.min, children: [
          TextField(controller: engagement, decoration: const InputDecoration(labelText: 'Engagement ID')),
          TextField(controller: reference, decoration: const InputDecoration(labelText: 'Change / authorization reference')),
          TextField(controller: root, decoration: const InputDecoration(labelText: 'Absolute repository root path on the scanner worker host')),
          TextField(controller: justification, minLines: 2, maxLines: 4,
              decoration: const InputDecoration(labelText: 'Business justification (min. 12 characters)')),
          const SizedBox(height: 8),
          const Text('This request authorizes repository-only static code, secret and dependency scans. Production and network/DAST targets are not enabled.',
              style: TextStyle(fontSize: 12)),
        ])),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx, false), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(ctx, true), child: const Text('Submit for approval')),
        ],
      ),
    );
    if (ok != true) return;
    await _run(() async {
      final now = DateTime.now().toUtc();
      final scope = <String, dynamic>{
        'workspace_id': _workspaceId,
        'engagement_id': engagement.text.trim(),
        'authorization_reference': reference.text.trim(),
        'starts_at': now.subtract(const Duration(minutes: 1)).toIso8601String(),
        'expires_at': now.add(const Duration(days: 1)).toIso8601String(),
        'allowed_scan_types': ['static_code', 'secret_scan', 'dependency_scan'],
        'allowed_domains': <String>[],
        'allowed_networks': <String>[],
        'repository_roots': [root.text.trim()],
        'allow_production': false,
      };
      await _service.requestApproval(scope, justification.text.trim());
      await _refresh();
    });
    engagement.dispose();
    reference.dispose();
    root.dispose();
    justification.dispose();
  }

  Future<String?> _reasonDialog(String title, String hint) async {
    final reason = TextEditingController();
    final result = await showDialog<String>(
      context: context,
      builder: (ctx) => AlertDialog(
        title: Text(title),
        content: TextField(controller: reason, minLines: 2, maxLines: 4,
            decoration: InputDecoration(labelText: hint)),
        actions: [
          TextButton(onPressed: () => Navigator.pop(ctx), child: const Text('Cancel')),
          FilledButton(onPressed: () => Navigator.pop(ctx, reason.text.trim()), child: const Text('Confirm')),
        ],
      ),
    );
    reason.dispose();
    return result;
  }

  Future<void> _decide(Map<String, dynamic> approval, bool approve) async {
    final reason = await _reasonDialog(
      approve ? 'Approve authorization' : 'Reject authorization',
      approve ? 'Review rationale (min. 8 characters)' : 'Rejection reason (min. 8 characters)',
    );
    if (reason == null) return;
    await _run(() async {
      if (approve) {
        await _service.approve(approval['approval_id'] as String, reason);
      } else {
        await _service.reject(approval['approval_id'] as String, reason);
      }
      await _refresh();
    });
  }

  Future<void> _activate(Map<String, dynamic> approval) async {
    final scope = Map<String, dynamic>.from(approval['scope'] as Map);
    await _run(() async {
      final result = await _service.createEngagement(
        scope, approval['approval_id'] as String,
      );
      _activeEngagement = result['engagement_id'] as String;
      _activeApproval = approval['approval_id'] as String;
      _activeScope = scope;
      await _refresh();
    });
  }

  Future<void> _submitScan() async {
    if (_workspaceId == null || _activeEngagement == null || _activeApproval == null || _activeScope == null) return;
    final roots = (_activeScope!['repository_roots'] as List).cast<String>();
    if (roots.isEmpty) {
      setState(() => _error = 'This authorization has no repository root.');
      return;
    }
    final scanner = await showDialog<String>(
      context: context,
      builder: (ctx) => SimpleDialog(
        title: const Text('Choose repository scanner'),
        children: [
          SimpleDialogOption(onPressed: () => Navigator.pop(ctx, 'semgrep'), child: const Text('Semgrep — static code analysis')),
          SimpleDialogOption(onPressed: () => Navigator.pop(ctx, 'gitleaks'), child: const Text('Gitleaks — secret detection')),
          SimpleDialogOption(onPressed: () => Navigator.pop(ctx, 'trivy'), child: const Text('Trivy — dependency / vulnerability scan')),
        ],
      ),
    );
    if (scanner == null) return;
    final types = {'semgrep': 'static_code', 'gitleaks': 'secret_scan', 'trivy': 'dependency_scan'};
    await _run(() async {
      await _service.submitScan(
        workspaceId: _workspaceId!,
        engagementId: _activeEngagement!,
        approvalId: _activeApproval!,
        scanType: types[scanner]!,
        scanner: scanner,
        target: roots.first,
      );
      await _refresh();
    });
  }

  Future<void> _revoke(String engagementId) async {
    final reason = await _reasonDialog('Revoke engagement', 'Reason for revocation (min. 8 characters)');
    if (reason == null || _workspaceId == null) return;
    await _run(() async {
      await _service.revoke(_workspaceId!, engagementId, reason);
      if (_activeEngagement == engagementId) {
        _activeEngagement = null;
        _activeApproval = null;
        _activeScope = null;
      }
      await _refresh();
    });
  }

  Future<void> _showEvidence(String jobId) async {
    if (_workspaceId == null) return;
    await _run(() async {
      final evidence = await _service.evidence(_workspaceId!, jobId);
      if (!mounted) return;
      final findings = (evidence['findings'] as List? ?? const []);
      await showDialog<void>(
        context: context,
        builder: (ctx) => AlertDialog(
          title: Text('Evidence • ${findings.length} findings'),
          content: SizedBox(width: 520, child: SingleChildScrollView(child: Text(
            findings.map((f) => '${f['severity']} • ${f['title']}\n${f['file']}:${f['line']}').join('\n\n').isEmpty
                ? 'No findings recorded.' : findings.map((f) => '${f['severity']} • ${f['title']}\n${f['file']}:${f['line']}').join('\n\n'),
          ))),
          actions: [TextButton(onPressed: () => Navigator.pop(ctx), child: const Text('Close'))],
        ),
      );
    });
  }

  @override
  Widget build(BuildContext context) {
    return Scaffold(
      appBar: AppBar(
        title: const Text('Application Security & Compliance'),
        actions: [
          if (_signedIn) IconButton(tooltip: 'Refresh', onPressed: _busy ? null : () => _run(_refresh), icon: const Icon(Icons.refresh)),
          if (_signedIn) IconButton(tooltip: 'Sign out', onPressed: _busy ? null : _signOut, icon: const Icon(Icons.logout)),
        ],
      ),
      body: _busy && !_signedIn
          ? const Center(child: CircularProgressIndicator())
          : !_signedIn
              ? Center(child: ConstrainedBox(
                  constraints: const BoxConstraints(maxWidth: 440),
                  child: Padding(padding: const EdgeInsets.all(24), child: Column(
                    mainAxisSize: MainAxisSize.min,
                    children: [
                      const Icon(Icons.security, size: 56),
                      const SizedBox(height: 16),
                      const Text('Sign in with your organization account', style: TextStyle(fontSize: 18), textAlign: TextAlign.center),
                      const SizedBox(height: 8),
                      const Text('Keycloak OIDC Authorization Code + PKCE. Workspace permissions and approvals are enforced by the on-prem API.',
                          textAlign: TextAlign.center),
                      const SizedBox(height: 20),
                      FilledButton.icon(onPressed: _busy ? null : _signIn, icon: const Icon(Icons.login), label: const Text('Sign in with Keycloak')),
                    ],
                  )),
                ))
              : RefreshIndicator(
                  onRefresh: _refresh,
                  child: ListView(
                    padding: const EdgeInsets.all(16),
                    children: [
                      if (_identity != null) Card(child: ListTile(
                        leading: const CircleAvatar(child: Icon(Icons.verified_user)),
                        title: Text(_identity!['display_name']?.toString() ?? 'Verified user'),
                        subtitle: Text(_identity!['email']?.toString() ?? ''),
                        trailing: const Chip(label: Text('OIDC verified')),
                      )),
                      Row(children: [
                        Expanded(child: DropdownButtonFormField<String>(
                          value: _workspaceId,
                          decoration: const InputDecoration(labelText: 'Workspace'),
                          items: _workspaces.map((w) => DropdownMenuItem<String>(
                            value: w['workspace_id'] as String,
                            child: Text('${w['name']} • ${w['role']}'),
                          )).toList(),
                          onChanged: _busy ? null : _selectWorkspace,
                        )),
                        const SizedBox(width: 8),
                        IconButton(onPressed: _busy ? null : _createWorkspace, tooltip: 'Create workspace', icon: const Icon(Icons.create_new_folder)),
                      ]),
                      if (_workspaces.isEmpty) const Card(child: Padding(
                        padding: EdgeInsets.all(16),
                        child: Text('No workspace membership is assigned to this identity. Ask a platform administrator to create a workspace and add you.'),
                      )),
                      if (_workspaceId != null) ...[
                        const SizedBox(height: 12),
                        _sectionTitle('Workspace members', Icons.groups),
                        ..._members.map((m) {
                          final owner = _workspaces.any((w) =>
                              w['workspace_id'] == _workspaceId &&
                              w['role'] == 'security_workspace_owner');
                          final subject = m['subject'] as String;
                          return ListTile(
                            dense: true,
                            leading: const Icon(Icons.person_outline),
                            title: Text(m['email']?.toString().isNotEmpty == true
                                ? m['email'] as String : subject),
                            subtitle: Text('Role: ${m['role']}'),
                            trailing: owner && subject != _identity?['subject']
                                ? PopupMenuButton<String>(
                                    tooltip: 'Manage member',
                                    onSelected: (value) => _manageMember(m, value),
                                    itemBuilder: (_) => const [
                                      PopupMenuItem(value: 'role', child: Text('Change role')),
                                      PopupMenuItem(value: 'remove', child: Text('Remove member')),
                                    ],
                                  )
                                : null,
                          );
                        }),
                        const Divider(),
                        Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
                          _sectionTitle('Authorization approvals', Icons.fact_check),
                          FilledButton.tonalIcon(
                            onPressed: _busy ? null : _requestApproval,
                            icon: const Icon(Icons.add),
                            label: const Text('Request scan'),
                          ),
                        ]),
                        ..._approvals.map((a) => Card(
                          child: Padding(padding: const EdgeInsets.all(12), child: Column(
                            crossAxisAlignment: CrossAxisAlignment.start,
                            children: [
                              Row(children: [
                                Expanded(child: Text(a['engagement_id']?.toString() ?? 'Engagement',
                                    style: const TextStyle(fontWeight: FontWeight.bold))),
                                Chip(label: Text(a['status']?.toString().toUpperCase() ?? 'UNKNOWN')),
                              ]),
                              Text(a['justification']?.toString() ?? ''),
                              Text('Requested by: ${a['requested_email'] ?? a['requested_by']}'),
                              if (a['status'] == 'pending' && _identity?['subject'] != a['requested_by'])
                                Wrap(spacing: 8, children: [
                                  OutlinedButton(onPressed: _busy ? null : () => _decide(a, true), child: const Text('Approve')),
                                  TextButton(onPressed: _busy ? null : () => _decide(a, false), child: const Text('Reject')),
                                ]),
                              if (a['status'] == 'approved' && a['consumed'] != true)
                                FilledButton.tonal(onPressed: _busy ? null : () => _activate(a), child: const Text('Activate approved engagement')),
                              if (a['status'] == 'approved' && a['consumed'] == true)
                                const Text('Approved engagement has been activated.'),
                            ],
                          )),
                        )),
                        const Divider(),
                        Row(mainAxisAlignment: MainAxisAlignment.spaceBetween, children: [
                          _sectionTitle('Scan jobs', Icons.radar),
                          if (_activeEngagement != null)
                            FilledButton.tonalIcon(onPressed: _busy ? null : _submitScan,
                                icon: const Icon(Icons.play_arrow), label: const Text('Run scan')),
                        ]),
                        if (_activeEngagement != null) Text('Active engagement: $_activeEngagement'),
                        ..._scans.map((s) => Card(child: ListTile(
                          leading: const Icon(Icons.document_scanner_outlined),
                          title: Text('${s['scanner'] ?? s['scan_type']} • ${s['status']}'),
                          subtitle: Text('Job: ${s['job_id']}'),
                          trailing: s['evidence_digest'] != null
                              ? IconButton(onPressed: _busy ? null : () => _showEvidence(s['job_id'] as String),
                                  tooltip: 'View findings', icon: const Icon(Icons.visibility))
                              : null,
                        ))),
                        ..._approvals.where((a) => a['status'] == 'approved' && a['consumed'] == true).map((a) => Align(
                          alignment: Alignment.centerRight,
                          child: TextButton.icon(
                            onPressed: _busy ? null : () => _revoke(a['engagement_id'] as String),
                            icon: const Icon(Icons.block), label: const Text('Revoke engagement'),
                          ),
                        )),
                      ],
                    ],
                  ),
                ),
      bottomNavigationBar: _error == null ? null : Material(
        color: Theme.of(context).colorScheme.errorContainer,
        child: Padding(padding: const EdgeInsets.all(12), child: Text(_error!)),
      ),
    );
  }

  Widget _sectionTitle(String title, IconData icon) => Row(
    mainAxisSize: MainAxisSize.min,
    children: [Icon(icon, size: 18), const SizedBox(width: 8), Text(title, style: const TextStyle(fontWeight: FontWeight.bold))],
  );

  @override
  void dispose() {
    _service.dispose();
    super.dispose();
  }
}
