import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'blue_hour.dart';
import 'factory_client.dart';
import 'teams_screen.dart';
import 'visible_refresh.dart';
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
  String? selectedTeamName;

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
    work.selectFilter(category: category, teamId: teamId);
  }

  Future<void> chooseTeam() async {
    final picker = TeamsScreen(
      client: widget.client,
      origin: widget.origin,
      onSignInRequired: widget.onSignInRequired,
      pickTeam: true,
      selectedTeamId: work.teamId,
    );
    final choice = await Navigator.of(
      context,
    ).push<TeamSelection>(MaterialPageRoute(builder: (_) => picker));
    if (choice != null && mounted) {
      setState(() => selectedTeamName = choice.team?.name);
      selectFilter(work.category, choice.team?.id);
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

  bool _isVisible() {
    final state = WidgetsBinding.instance.lifecycleState;
    return mounted &&
        (state == null || state == AppLifecycleState.resumed) &&
        (ModalRoute.of(context)?.isCurrent ?? true);
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: work,
    builder: (context, _) => VisibleRefresh(
      key: ValueKey((work.category, work.teamId)),
      scope: (widget.client, widget.origin),
      now: widget.client.now,
      retryIn: () => widget.client.retryIn(widget.origin),
      onRefresh: () => work.refresh(isVisible: _isVisible),
      enabled: work.eligible,
      child: _WorkScaffold(
        title: 'Work items',
        refreshTooltip: 'Refresh work items',
        refreshKey: 'work-refresh',
        canRead: work.canRefresh,
        client: widget.client,
        origin: widget.origin,
        body: _list,
      ),
    ),
  );

  Widget _filters() {
    final roles = BlueHourRoles.of(context);
    final category = workCategoryLabels[work.category]!;
    final team = work.teamId == null
        ? 'All teams'
        : selectedTeamName ?? 'Team ${work.teamId}';
    return Padding(
      padding: const EdgeInsets.fromLTRB(20, 8, 20, 8),
      child: Wrap(
        spacing: 8,
        children: [
          MenuAnchor(
            menuChildren: [
              for (final entry in workCategoryLabels.entries)
                Semantics(
                  selected: entry.key == work.category,
                  child: MenuItemButton(
                    key: ValueKey('work-category-${entry.key}'),
                    style: entry.key == work.category
                        ? MenuItemButton.styleFrom(
                            backgroundColor: roles.accent,
                            foregroundColor: roles.onAccent,
                          )
                        : null,
                    trailingIcon: entry.key == work.category
                        ? const Icon(Icons.check)
                        : null,
                    onPressed: () => selectFilter(entry.key, work.teamId),
                    child: Text(entry.value),
                  ),
                ),
            ],
            builder: (context, menu, _) => OutlinedButton.icon(
              key: const ValueKey('work-category'),
              onPressed: () => menu.isOpen ? menu.close() : menu.open(),
              icon: const Icon(Icons.filter_list),
              label: Text(
                category,
                semanticsLabel: 'Filter by category: $category',
              ),
            ),
          ),
          OutlinedButton.icon(
            key: const ValueKey('work-team'),
            onPressed: chooseTeam,
            icon: const Icon(Icons.groups_outlined),
            label: Text(team, semanticsLabel: 'Filter by team: $team'),
          ),
        ],
      ),
    );
  }

  Widget _list(BuildContext context, VoidCallback? refresh, String? rateLimit) {
    if (work.signInRequired) return const SizedBox.shrink();
    return CustomScrollView(
      key: const ValueKey('work-list'),
      controller: scroll,
      physics: const AlwaysScrollableScrollPhysics(),
      slivers: [
        SliverToBoxAdapter(child: _filters()),
        SliverPadding(
          padding: const EdgeInsets.fromLTRB(20, 8, 20, 4),
          sliver: SliverToBoxAdapter(
            child: _listStatus(context, refresh, rateLimit),
          ),
        ),
        SliverList.builder(
          itemCount: work.items.length,
          itemBuilder: (context, index) {
            final item = work.items[index];
            final owner = item.owner ?? 'Not reported';
            return Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                const Divider(height: 1, indent: 20, endIndent: 20),
                ListTile(
                  key: ValueKey('work-item-${item.id}'),
                  contentPadding: const EdgeInsets.symmetric(
                    horizontal: 20,
                    vertical: 4,
                  ),
                  title: Text(item.title),
                  subtitle: Column(
                    crossAxisAlignment: CrossAxisAlignment.start,
                    children: [
                      Text(
                        '${item.state}\nOwner: $owner',
                        semanticsLabel: 'State: ${item.state}. Owner: $owner',
                      ),
                      Padding(
                        padding: const EdgeInsets.only(top: 4),
                        child: _WorkCategory(item.category),
                      ),
                    ],
                  ),
                  trailing: const Icon(Icons.chevron_right),
                  onTap: () => openItem(item.id),
                ),
                Padding(
                  padding: const EdgeInsets.fromLTRB(20, 0, 20, 8),
                  child: _WorkLinks(item),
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
                    _Notice(
                      'Could not load the next page.',
                      message: rateLimit,
                    ),
                  if (work.pending == WorkRead.nextPage)
                    const LinearProgressIndicator(
                      semanticsLabel: 'Reading next page',
                    ),
                  OutlinedButton(
                    key: const ValueKey('work-load-more'),
                    onPressed: refresh == null
                        ? null
                        : () => VisibleRefresh.manual(
                            context,
                            onRefresh: work.loadMore,
                          ),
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
    );
  }

  Widget _listStatus(
    BuildContext context,
    VoidCallback? refresh,
    String? rateLimit,
  ) {
    final total = work.total;
    final busy = work.pending == WorkRead.firstPage;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (busy && total == null)
          const LinearProgressIndicator(semanticsLabel: 'Reading work items'),
        if (work.unknownTeam)
          const _Notice(
            'No team with that ID',
            message: 'Choose another team to see its work.',
          )
        else if ((work.failed == WorkRead.firstPage ||
                (total == null && rateLimit != null)) &&
            (total != null || !busy))
          _Notice(
            total == null ? 'Work items unavailable' : 'Stale · refresh failed',
            message:
                rateLimit ??
                (total == null
                    ? 'Check the controller connection, then retry.'
                    : 'Showing the last successful read.'),
            onRetry: refresh,
          ),
        if (work.lastRead case final time?)
          Text('Last successful read: ${_localStamp(time)}'),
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
  DateTime? lastRead;

  bool get eligible =>
      failure != _DetailFailure.signInRequired &&
      failure != _DetailFailure.gone;

  Future<void> refresh() async {
    if (busy || !eligible) return;
    final onSignInRequired = widget.onSignInRequired;
    setState(() => busy = true);
    try {
      final result = await widget.client.workItem(widget.origin, widget.id);
      if (!mounted) return;
      item = result;
      lastRead = widget.client.now();
      failure = null;
    } on SignInRequired {
      if (mounted) {
        item = null;
        lastRead = null;
        failure = _DetailFailure.signInRequired;
      }
      onSignInRequired();
    } on WorkItemGone {
      if (!mounted) return;
      item = null;
      lastRead = null;
      failure = _DetailFailure.gone;
    } on FactoryReadException {
      if (!mounted) return;
      failure = _DetailFailure.unavailable;
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) => VisibleRefresh(
    key: ValueKey(widget.id),
    scope: (widget.client, widget.origin),
    now: widget.client.now,
    retryIn: () => widget.client.retryIn(widget.origin),
    onRefresh: refresh,
    enabled: eligible,
    child: _WorkScaffold(
      title: 'Work item',
      refreshTooltip: 'Refresh work item',
      refreshKey: 'work-detail-refresh',
      canRead: !busy && eligible,
      client: widget.client,
      origin: widget.origin,
      body: _detail,
    ),
  );

  Widget _detail(BuildContext context, VoidCallback? retry, String? rateLimit) {
    final current = item;
    return ListView(
      physics: const AlwaysScrollableScrollPhysics(),
      padding: const EdgeInsets.fromLTRB(20, 12, 20, 32),
      children: [
        if (busy && current == null)
          const LinearProgressIndicator(semanticsLabel: 'Reading work item'),
        if (failure == _DetailFailure.gone && !busy)
          const _Notice(
            'Work item no longer available',
            message: 'Go back to the work list to choose another item.',
          ),
        if ((failure == _DetailFailure.unavailable ||
                (eligible && current == null && rateLimit != null)) &&
            (current != null || !busy))
          _Notice(
            current == null
                ? 'Work item unavailable'
                : 'Stale · refresh failed',
            message:
                rateLimit ??
                (current == null
                    ? 'Check the controller connection, then retry.'
                    : 'Showing the last successful read.'),
            onRetry: retry,
          ),
        if (current != null) ...[
          if (lastRead case final time?)
            Text('Last successful read: ${_localStamp(time)}'),
          Semantics(
            header: true,
            child: Text(
              current.title,
              style: Theme.of(context).textTheme.headlineMedium,
            ),
          ),
          const SizedBox(height: 4),
          Text(
            current.repository ?? 'Repository not reported',
            semanticsLabel:
                'Repository: ${current.repository ?? 'Not reported'}',
          ),
          _WorkLinks(current),
          const SizedBox(height: 20),
          _DetailField('State', current.state),
          _DetailField(
            'Category',
            workCategoryLabels[current.category] ?? current.category,
            child: _WorkCategory(current.category),
          ),
          _DetailField('Owner', current.owner ?? 'Not reported'),
          _DetailField('Team', '${current.teamName} · ${current.teamId}'),
          if (current.waitingSummary case final summary?)
            _DetailField('Waiting', summary),
        ],
      ],
    );
  }
}

class _WorkLinks extends StatelessWidget {
  const _WorkLinks(this.item);
  final WorkItem item;

  static const _platform = MethodChannel('synth_mobile/github');

  Future<void> _open(BuildContext context, Uri url) async {
    final opened = await _platform.invokeMethod<bool>('openExternal', '$url');
    if (opened != true && context.mounted) {
      ScaffoldMessenger.of(context).showSnackBar(
        const SnackBar(
          content: Text('No app available to open this GitHub link.'),
        ),
      );
    }
  }

  Widget _reference(
    BuildContext context,
    GitHubReference ref, {
    bool isPullRequest = false,
  }) {
    final number = ref.number;
    final kind = isPullRequest ? 'pull request' : 'issue';
    if (number == null) {
      return Text(
        isPullRequest ? 'PR number unavailable' : 'Issue number unavailable',
      );
    }
    final label = isPullRequest ? 'PR #$number' : '#$number';
    final url = ref.url;
    if (url == null) return Text(label, semanticsLabel: '$kind #$number');
    return ActionChip(
      avatar: const Icon(Icons.open_in_new, size: 16),
      label: Text(label, semanticsLabel: 'Open $kind #$number on GitHub'),
      materialTapTargetSize: MaterialTapTargetSize.padded,
      visualDensity: VisualDensity.standard,
      onPressed: () => _open(context, url),
    );
  }

  @override
  Widget build(BuildContext context) => Wrap(
    spacing: 8,
    crossAxisAlignment: WrapCrossAlignment.center,
    children: [
      _reference(context, item.issue),
      if (item.pullRequest case final pr?)
        _reference(context, pr, isPullRequest: true),
    ],
  );
}

class _WorkCategory extends StatelessWidget {
  const _WorkCategory(this.category);
  final String category;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final colors = BlueHourRoles.of(context).workCategory(category);
    final label = workCategoryLabels[category] ?? category;
    return Badge(
      backgroundColor:
          colors?.fill ?? theme.colorScheme.surfaceContainerHighest,
      textColor: colors?.ink ?? theme.colorScheme.onSurfaceVariant,
      textStyle: theme.textTheme.labelLarge,
      padding: const EdgeInsets.symmetric(horizontal: 8, vertical: 2),
      label: Text(label, semanticsLabel: 'Category: $label'),
    );
  }
}

class _DetailField extends StatelessWidget {
  const _DetailField(this.label, this.value, {this.child});
  final String label;
  final String value;
  final Widget? child;

  @override
  Widget build(BuildContext context) => Semantics(
    label: '$label: $value',
    excludeSemantics: true,
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const Divider(),
        Text(label, style: Theme.of(context).textTheme.labelLarge),
        child ?? Text(value, style: Theme.of(context).textTheme.bodyLarge),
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

String _localStamp(DateTime time) =>
    time.toLocal().toIso8601String().split('.').first.replaceFirst('T', ' ');

class _WorkScaffold extends StatefulWidget {
  const _WorkScaffold({
    required this.title,
    required this.refreshTooltip,
    required this.refreshKey,
    required this.client,
    required this.origin,
    required this.canRead,
    required this.body,
  });

  final String title;
  final String refreshTooltip;
  final String refreshKey;
  final FactoryClient client;
  final Uri origin;
  final bool canRead;
  final Widget Function(BuildContext, VoidCallback?, String?) body;

  @override
  State<_WorkScaffold> createState() => _WorkScaffoldState();
}

class _WorkScaffoldState extends State<_WorkScaffold> {
  Timer? retryTimer;

  @override
  void dispose() {
    retryTimer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final current = ModalRoute.isCurrentOf(context) ?? true;
    final remaining = widget.client.retryIn(widget.origin);
    final limited = remaining > Duration.zero;
    if (current && limited) {
      // Re-enable manual actions at expiry; only VisibleRefresh schedules reads.
      retryTimer ??= Timer(remaining, () => setState(() => retryTimer = null));
    }
    final canRefresh = current && widget.canRead && !limited;
    Future<void> refresh() => VisibleRefresh.manual(context);
    final rateLimit = limited
        ? 'Rate limited. Try again at ${_localStamp(widget.client.now().add(remaining))}.'
        : null;
    return Scaffold(
      resizeToAvoidBottomInset: false,
      appBar: AppBar(
        title: Text(widget.title),
        actions: [
          IconButton(
            key: ValueKey(widget.refreshKey),
            tooltip: widget.refreshTooltip,
            icon: const Icon(Icons.refresh),
            onPressed: canRefresh ? refresh : null,
          ),
        ],
      ),
      body: SafeArea(
        child: Align(
          alignment: Alignment.topCenter,
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 640),
            child: RefreshIndicator(
              onRefresh: refresh,
              semanticsLabel: widget.refreshTooltip,
              notificationPredicate: (notification) =>
                  canRefresh &&
                  defaultScrollNotificationPredicate(notification),
              child: widget.body(
                context,
                canRefresh ? refresh : null,
                rateLimit,
              ),
            ),
          ),
        ),
      ),
    );
  }
}
