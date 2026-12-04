import 'dart:async';

import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'work_list_controller.dart';

const workCategoryLabels = {
  'all': 'All work',
  'attention': 'Needs attention',
  'queued': 'Queued',
  'active': 'Active',
  'review': 'In review',
  'split': 'Split',
  'waiting': 'Waiting',
  'finished': 'Finished',
  'unknown': 'Unknown',
};

class WorkListScreen extends StatefulWidget {
  const WorkListScreen({
    super.key,
    required this.client,
    required this.origin,
    required this.category,
    this.teamId,
    required this.onSignInRequired,
  });

  final FactoryClient client;
  final Uri origin;
  final String category;
  final int? teamId;
  final VoidCallback onSignInRequired;

  @override
  State<WorkListScreen> createState() => _WorkListScreenState();
}

class _WorkListScreenState extends State<WorkListScreen> {
  late final WorkListController work;
  final scroll = ScrollController();

  @override
  void initState() {
    super.initState();
    work = WorkListController(
      widget.client,
      widget.origin,
      category: widget.category,
      teamId: widget.teamId,
      onSignInRequired: widget.onSignInRequired,
    );
    unawaited(work.refresh());
  }

  @override
  void dispose() {
    work.dispose();
    scroll.dispose();
    super.dispose();
  }

  void selectFilter(String category, int? teamId) {
    if (category == work.category && teamId == work.teamId) return;
    if (scroll.hasClients) scroll.jumpTo(0);
    unawaited(work.selectFilter(category: category, teamId: teamId));
  }

  Future<void> chooseTeam() async {
    // Null cancels the dialog. An empty field explicitly selects all teams.
    final choice = await showDialog<String>(
      context: context,
      builder: (_) => _TeamDialog(teamId: work.teamId),
    );
    if (choice != null && mounted) {
      selectFilter(work.category, int.tryParse(choice, radix: 10));
    }
  }

  void openItem(int id) {
    final detail = _WorkDetailScreen(
      client: widget.client,
      origin: widget.origin,
      id: id,
      onSignInRequired: widget.onSignInRequired,
    );
    Navigator.of(context).push(MaterialPageRoute<void>(builder: (_) => detail));
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: work,
    builder: (context, _) => _WorkScaffold(
      title: 'Work items',
      refreshTooltip: 'Refresh work items',
      refreshKey: 'work-refresh',
      onRefresh: work.canRefresh ? work.refresh : null,
      child: work.signInRequired
          ? const SizedBox.shrink()
          : Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Padding(
                  padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
                  child: Wrap(
                    spacing: 8,
                    children: [
                      MenuAnchor(
                        menuChildren: [
                          for (final entry in workCategoryLabels.entries)
                            MenuItemButton(
                              key: ValueKey('work-category-${entry.key}'),
                              onPressed: () =>
                                  selectFilter(entry.key, work.teamId),
                              child: Text(entry.value),
                            ),
                        ],
                        builder: (context, menu, _) => OutlinedButton.icon(
                          key: const ValueKey('work-category'),
                          onPressed: () =>
                              menu.isOpen ? menu.close() : menu.open(),
                          icon: const Icon(Icons.filter_list),
                          label: Text(workCategoryLabels[work.category]!),
                        ),
                      ),
                      OutlinedButton.icon(
                        key: const ValueKey('work-team'),
                        onPressed: chooseTeam,
                        icon: const Icon(Icons.groups_outlined),
                        label: Text(
                          work.teamId == null
                              ? 'All teams'
                              : 'Team ${work.teamId}',
                        ),
                      ),
                    ],
                  ),
                ),
                Expanded(
                  child: CustomScrollView(
                    key: const ValueKey('work-list'),
                    controller: scroll,
                    slivers: [
                      SliverPadding(
                        padding: const EdgeInsets.fromLTRB(20, 8, 20, 4),
                        sliver: SliverToBoxAdapter(child: _listStatus(context)),
                      ),
                      SliverList.builder(
                        itemCount: work.items.length,
                        itemBuilder: (_, index) {
                          final item = work.items[index];
                          return Column(
                            children: [
                              const Divider(
                                height: 1,
                                indent: 20,
                                endIndent: 20,
                              ),
                              ListTile(
                                key: ValueKey('work-item-${item.id}'),
                                contentPadding: const EdgeInsets.symmetric(
                                  horizontal: 20,
                                  vertical: 4,
                                ),
                                title: Text(item.title),
                                subtitle: Text(
                                  '#${item.issueNumber} · ${item.state}\n'
                                  'Owner: ${item.owner ?? 'Not reported'}',
                                ),
                                trailing: const Icon(Icons.chevron_right),
                                onTap: () => openItem(item.id),
                              ),
                            ],
                          );
                        },
                      ),
                      if (work.hasMore && work.failed != WorkRead.firstPage)
                        SliverPadding(
                          padding: const EdgeInsets.fromLTRB(20, 12, 20, 32),
                          sliver: SliverToBoxAdapter(
                            child: Column(
                              children: [
                                if (work.failed == WorkRead.nextPage)
                                  const _Notice(
                                    'Could not load the next page.',
                                  ),
                                if (work.pending == WorkRead.nextPage)
                                  const LinearProgressIndicator(
                                    semanticsLabel: 'Reading next page',
                                  ),
                                OutlinedButton(
                                  key: const ValueKey('work-load-more'),
                                  onPressed: work.canRefresh
                                      ? work.loadMore
                                      : null,
                                  child: Text(
                                    work.failed == WorkRead.nextPage
                                        ? 'Retry next page'
                                        : 'Load more',
                                  ),
                                ),
                              ],
                            ),
                          ),
                        ),
                    ],
                  ),
                ),
              ],
            ),
    ),
  );

  Widget _listStatus(BuildContext context) {
    final total = work.total;
    final busy = work.pending == WorkRead.firstPage;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (busy)
          const LinearProgressIndicator(semanticsLabel: 'Reading work items'),
        if (work.failed == WorkRead.firstPage && (total != null || !busy))
          _Notice(
            total == null ? 'Work items unavailable' : 'Stale · refresh failed',
            message: total == null
                ? 'Check the controller connection, then retry.'
                : 'Showing the last successful read.',
            onRetry: work.canRefresh ? work.refresh : null,
          ),
        if (total != null && work.items.isEmpty && !work.hasMore)
          const _Notice(
            'No matching work items',
            message: 'Choose another category or team to see more work.',
          )
        else if (total != null)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: Text(
              '${work.items.length} loaded · $total matching',
              style: Theme.of(context).textTheme.labelLarge,
            ),
          ),
      ],
    );
  }
}

class _TeamDialog extends StatefulWidget {
  const _TeamDialog({required this.teamId});
  final int? teamId;

  @override
  State<_TeamDialog> createState() => _TeamDialogState();
}

class _TeamDialogState extends State<_TeamDialog> {
  late String input = widget.teamId?.toString() ?? '';
  String? error;

  void apply() {
    final text = input.trim();
    final id = int.tryParse(text, radix: 10);
    if (text.isNotEmpty && (id == null || id < 1)) {
      setState(() => error = 'Enter a positive team ID.');
      return;
    }
    Navigator.of(context).pop(text);
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    title: const Text('Filter by team'),
    scrollable: true,
    content: TextFormField(
      key: const ValueKey('work-team-id'),
      initialValue: input,
      keyboardType: TextInputType.number,
      textInputAction: TextInputAction.done,
      decoration: InputDecoration(
        labelText: 'Team ID',
        helperText: 'Leave blank for all teams.',
        errorText: error,
      ),
      onChanged: (value) {
        input = value;
        if (error != null) setState(() => error = null);
      },
      onFieldSubmitted: (_) => apply(),
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: const Text('Cancel'),
      ),
      FilledButton(
        key: const ValueKey('work-team-apply'),
        onPressed: apply,
        child: const Text('Apply'),
      ),
    ],
  );
}

class _WorkDetailScreen extends StatefulWidget {
  const _WorkDetailScreen({
    required this.client,
    required this.origin,
    required this.id,
    required this.onSignInRequired,
  });

  final FactoryClient client;
  final Uri origin;
  final int id;
  final VoidCallback onSignInRequired;

  @override
  State<_WorkDetailScreen> createState() => _WorkDetailScreenState();
}

enum _DetailFailure { unavailable, gone, signInRequired }

class _WorkDetailScreenState extends State<_WorkDetailScreen> {
  WorkItem? item;
  _DetailFailure? failure;
  bool busy = false;

  @override
  void initState() {
    super.initState();
    unawaited(refresh());
  }

  Future<void> refresh() async {
    if (busy || failure == _DetailFailure.signInRequired) return;
    final onSignInRequired = widget.onSignInRequired;
    setState(() => busy = true);
    try {
      final result = await widget.client.workItem(widget.origin, widget.id);
      if (!mounted) return;
      item = result;
      failure = null;
    } on SignInRequired {
      if (mounted) {
        item = null;
        failure = _DetailFailure.signInRequired;
      }
      onSignInRequired();
    } on WorkItemGone {
      if (!mounted) return;
      item = null;
      failure = _DetailFailure.gone;
    } on FactoryReadException {
      if (!mounted) return;
      failure = _DetailFailure.unavailable;
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final current = item;
    final canRefresh = !busy && failure != _DetailFailure.signInRequired;
    return _WorkScaffold(
      title: 'Work item',
      refreshTooltip: 'Refresh work item',
      refreshKey: 'work-detail-refresh',
      onRefresh: canRefresh ? refresh : null,
      child: ListView(
        padding: const EdgeInsets.fromLTRB(20, 12, 20, 32),
        children: [
          if (busy)
            const LinearProgressIndicator(semanticsLabel: 'Reading work item'),
          if (failure == _DetailFailure.gone && !busy)
            const _Notice(
              'Work item no longer available',
              message: 'Go back to the work list to choose another item.',
            ),
          if (failure == _DetailFailure.unavailable &&
              (current != null || !busy))
            _Notice(
              current == null
                  ? 'Work item unavailable'
                  : 'Stale · refresh failed',
              message: current == null
                  ? 'Check the controller connection, then retry.'
                  : 'Showing the last successful read.',
              onRetry: canRefresh ? refresh : null,
            ),
          if (current != null) ...[
            Text(
              current.title,
              style: Theme.of(context).textTheme.headlineMedium,
            ),
            const SizedBox(height: 4),
            Text('${current.repository} · #${current.issueNumber}'),
            const SizedBox(height: 20),
            _DetailField('State', current.state),
            _DetailField(
              'Category',
              workCategoryLabels[current.category] ?? current.category,
            ),
            _DetailField('Owner', current.owner ?? 'Not reported'),
            _DetailField('Team', '${current.teamName} · ${current.teamId}'),
            if (current.waitingSummary case final summary?)
              _DetailField('Waiting', summary),
          ],
        ],
      ),
    );
  }
}

class _DetailField extends StatelessWidget {
  const _DetailField(this.label, this.value);
  final String label;
  final String value;

  @override
  Widget build(BuildContext context) => MergeSemantics(
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const Divider(),
        Text(label, style: Theme.of(context).textTheme.labelLarge),
        Text(value, style: Theme.of(context).textTheme.bodyLarge),
        const SizedBox(height: 4),
      ],
    ),
  );
}

class _Notice extends StatelessWidget {
  const _Notice(this.title, {this.message, this.onRetry});
  final String title;
  final String? message;
  final VoidCallback? onRetry;

  @override
  Widget build(BuildContext context) => Padding(
    padding: const EdgeInsets.symmetric(vertical: 8),
    child: Semantics(
      liveRegion: true,
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(title, style: Theme.of(context).textTheme.titleMedium),
          if (message != null) Text(message!),
          if (onRetry != null)
            TextButton(onPressed: onRetry, child: const Text('Retry')),
        ],
      ),
    ),
  );
}

class _WorkScaffold extends StatelessWidget {
  const _WorkScaffold({
    required this.title,
    required this.refreshTooltip,
    required this.refreshKey,
    required this.onRefresh,
    required this.child,
  });

  final String title;
  final String refreshTooltip;
  final String refreshKey;
  final VoidCallback? onRefresh;
  final Widget child;

  @override
  Widget build(BuildContext context) => Scaffold(
    resizeToAvoidBottomInset: false,
    appBar: AppBar(
      title: Text(title),
      actions: [
        IconButton(
          key: ValueKey(refreshKey),
          tooltip: refreshTooltip,
          icon: const Icon(Icons.refresh),
          onPressed: onRefresh,
        ),
      ],
    ),
    body: SafeArea(
      child: Align(
        alignment: Alignment.topCenter,
        child: ConstrainedBox(
          constraints: const BoxConstraints(maxWidth: 640),
          child: child,
        ),
      ),
    ),
  );
}
