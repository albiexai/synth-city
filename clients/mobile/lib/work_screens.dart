import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'blue_hour.dart';
import 'campaign_title.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'read_components.dart';
import 'read_scaffold.dart';
import 'relative_time.dart';
import 'teams_screen.dart';
import 'terminal_screen.dart';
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
  'deferred': 'Deferred',
  'finished': 'Finished',
  'unknown': 'Unknown',
};

// Factory WorkTable/stateLabel uses the projected category's wording except
// for merged work and explicit split/waiting dispositions. Keep the mobile
// filter names above: a category and the state of one item are distinct.
const _workStateLabels = {
  'pending': 'Queued',
  'dispatched': 'In progress',
  'verifying': 'In progress',
  'awaiting_human_review': 'Needs review',
  'ready_for_review': 'Needs review',
  'escalated': 'Needs attention',
  'failed': 'Needs attention',
  'merged': 'Merged',
  'completed': 'Finished',
  'cancelled': 'Finished',
  'split': 'Split',
  'waiting': 'Waiting',
  'deferred': 'Deferred',
};

String? _stateLabel(WorkItem item) {
  if (item.dependencyIssue case final issue?) return 'Waiting for #$issue';
  if (item.splitProgress case final progress?) {
    final parts = progress.total == 1 ? 'part' : 'parts';
    return 'Split into ${progress.total} $parts · ${progress.merged} merged';
  }
  return _workStateLabels[item.state];
}

void openWorkItem(
  BuildContext context, {
  required FactoryClient client,
  required Uri origin,
  required int id,
  required VoidCallback onSignInRequired,
}) {
  Navigator.of(context).push<void>(
    mobileRoute(context, (_) => _WorkDetailScreen(
      client: client,
      origin: origin,
      id: id,
      onSignInRequired: onSignInRequired,
    )),
  );
}

class WorkListScreen extends StatefulWidget {
  const WorkListScreen({
    super.key,
    required this.client,
    required this.origin,
    required this.category,
    this.teamId,
    this.startAllTime = false,
    this.campaignId,
    required this.onSignInRequired,
  });

  final FactoryClient client;
  final Uri origin;
  final String category;
  final int? teamId;
  final bool startAllTime;
  final int? campaignId;
  final VoidCallback onSignInRequired;

  @override
  State<WorkListScreen> createState() => _WorkListScreenState();
}

class _WorkListScreenState extends State<WorkListScreen> {
  late final WorkListController work;
  final scroll = ScrollController();
  String? selectedTeamName;
  bool filterMenuOpen = false;
  bool interrupted = false;

  @override
  void initState() {
    super.initState();
    work = WorkListController(
      widget.client,
      widget.origin,
      category: widget.category,
      teamId: widget.teamId,
      startAllTime: widget.startAllTime,
      campaignId: widget.campaignId,
      onSignInRequired: widget.onSignInRequired,
    );
  }

  @override
  void dispose() {
    work.dispose();
    scroll.dispose();
    super.dispose();
  }

  void selectFilter(String category, int? teamId, {String? teamName}) {
    if (widget.client.retryIn(widget.origin) > Duration.zero) return;
    if (teamName != null && selectedTeamName != teamName) {
      setState(() => selectedTeamName = teamName);
    } else if (teamId == null) {
      selectedTeamName = null;
    }
    if (category == work.category && teamId == work.teamId) return;
    if (scroll.hasClients) scroll.jumpTo(0);
    work.selectFilter(category: category, teamId: teamId);
  }

  void clearFilters() => selectFilter('all', null);

  void selectScope(String scope) {
    if (widget.client.retryIn(widget.origin) > Duration.zero) return;
    final allTime = scope == 'all';
    if (work.allTime == allTime) return;
    if (scroll.hasClients) scroll.jumpTo(0);
    work.selectScope(allTime: allTime);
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
    ).push<TeamSelection>(mobileRoute(context, (_) => picker));
    if (choice != null && mounted) {
      selectFilter(work.category, choice.team?.id, teamName: choice.team?.name);
    }
  }

  bool _isVisible() {
    interrupted =
        !mounted || filterMenuOpen || !VisibleRefresh.isVisible(context);
    return !interrupted;
  }

  @override
  Widget build(BuildContext context) => ListenableBuilder(
    listenable: work,
    builder: (context, _) => VisibleRefresh(
      key: ValueKey((work.category, work.teamId, work.allTime)),
      scope: (widget.client, widget.origin),
      now: widget.client.now,
      retryIn: () => widget.client.retryIn(widget.origin),
      onRefresh: () => work.refresh(isVisible: _isVisible),
      interrupted: () => interrupted,
      enabled: work.eligible && !filterMenuOpen,
      child: ReadScaffold(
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

  Widget _filterMenu({
    required String filter,
    required bool active,
    required String selected,
    required Map<String, String> labels,
    required ValueChanged<String> onSelect,
    required bool limited,
  }) {
    final roles = BlueHourRoles.of(context);
    final label = labels[selected]!;
    return MenuAnchor(
      onOpen: () => setState(() => filterMenuOpen = true),
      onClose: () => setState(() => filterMenuOpen = false),
      menuChildren: [
        for (final entry in labels.entries)
          Semantics(
            selected: entry.key == selected,
            child: MenuItemButton(
              key: ValueKey('work-$filter-${entry.key}'),
              style: entry.key == selected
                  ? MenuItemButton.styleFrom(
                      backgroundColor: roles.accent,
                      foregroundColor: roles.onAccent,
                    )
                  : null,
              trailingIcon: entry.key == selected ? const Icon(Icons.check) : null,
              onPressed: () => onSelect(entry.key),
              child: Text(entry.value),
            ),
          ),
      ],
      builder: (context, menu, _) => _FilterChoice(
        filter: filter,
        label: label,
        active: active,
        onPressed: limited ? null : () => menu.isOpen ? menu.close() : menu.open(),
      ),
    );
  }

  Widget _filters({required bool limited}) {
    final team = work.teamId == null
        ? 'All teams'
        : selectedTeamName ?? 'Team ${work.teamId}';
    return Padding(
      padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 4),
      child: Wrap(
        spacing: 6,
        children: [
          // Scope comes first even if a long category or team needs another run.
          if (work.canChooseScope)
            _filterMenu(
              filter: 'scope',
              active: !work.allTime,
              selected: work.allTime ? 'all' : 'campaign',
              labels: const {'campaign': 'This campaign', 'all': 'All time'},
              onSelect: selectScope,
              limited: limited,
            ),
          _filterMenu(
            filter: 'category',
            active: work.category != 'all',
            selected: work.category,
            labels: workCategoryLabels,
            onSelect: (category) => selectFilter(category, work.teamId),
            limited: limited,
          ),
          _FilterChoice(
            filter: 'team',
            label: team,
            active: work.teamId != null,
            onPressed: limited ? null : chooseTeam,
          ),
        ],
      ),
    );
  }

  Widget _list(BuildContext context, VoidCallback? refresh, String? rateLimit) {
    if (work.signInRequired) return const SizedBox.shrink();
    final loadMore = refresh == null
        ? null
        : () => VisibleRefresh.manual(
            context,
            onRefresh: () => work.loadMore(isVisible: _isVisible),
          );
    return CustomScrollView(
      key: const ValueKey('work-list'),
      controller: scroll,
      physics: const AlwaysScrollableScrollPhysics(),
      slivers: [
        SliverToBoxAdapter(child: _filters(limited: rateLimit != null)),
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
            return Padding(
              padding: const EdgeInsets.fromLTRB(20, 0, 20, 6),
              child: _WorkCard(
                item: item,
                onTap: () => openWorkItem(
                  context,
                  client: widget.client,
                  origin: widget.origin,
                  id: item.id,
                  onSignInRequired: widget.onSignInRequired,
                ),
              ),
            );
          },
        ),
        if (work.hasMore && work.failed != WorkRead.firstPage)
          SliverPadding(
            padding: const EdgeInsets.fromLTRB(20, 12, 20, 32),
            sliver: SliverToBoxAdapter(
              child: work.failed == WorkRead.nextPage
                  ? ReadStaleBanner(
                      message: rateLimit == null
                          ? 'Could not load the next page. Showing loaded items.'
                          : 'Next page paused. $rateLimit',
                      onRetry: loadMore,
                    )
                  : work.pending == WorkRead.nextPage
                  ? const ReadSkeleton(label: 'Reading next page')
                  : OutlinedButton(
                      key: const ValueKey('work-load-more'),
                      style: OutlinedButton.styleFrom(
                        foregroundColor: Theme.of(context).colorScheme.primary,
                      ),
                      onPressed: loadMore,
                      child: const Text('Load more'),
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
    final campaign = work.campaign;
    final showScopeTotal = campaign != null && work.category == 'all';
    final count = (showScopeTotal ? campaign.inScope : null) ?? total;
    final busy = work.pending == WorkRead.firstPage;
    final filtered = work.category != 'all' || work.teamId != null;
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (work.refusal case final refusal?)
          NotAllowedNotice(refusal)
        else if (total == null &&
            !work.unknownTeam &&
            (busy || (work.failed == null && rateLimit == null)))
          const ReadSkeleton(label: 'Reading work items')
        else if (work.unknownTeam)
          ReadNotice(
            icon: Icons.group_off_outlined,
            title: 'No team with that ID',
            message: 'Choose another team to see its work.',
            action: 'Clear filters',
            onAction: rateLimit == null ? clearFilters : null,
          )
        else if (work.failed == WorkRead.firstPage ||
            (rateLimit != null && work.failed != WorkRead.nextPage))
          _ReadFailure(
            resource: 'Work items',
            cached: total != null,
            rateLimit: rateLimit,
            retry: refresh,
          ),
        if (work.lastRead case final time?)
          RelativeReadTime(time: time, clock: widget.client.now),
        if (count != null)
          Padding(
            padding: const EdgeInsets.only(bottom: 8),
            child: _countHeading(
              context,
              count: count,
              campaign: campaign,
              scopeTotal: showScopeTotal && campaign.inScope != null,
            ),
          ),
        if (showScopeTotal && campaign.inScope == null)
          const Text('Campaign total unavailable.')
        else if (showScopeTotal && count != total)
          Text('$total tracked ${total == 1 ? 'work item matches' : 'work items match'}.'),
        if (work.hasMore) Text('${work.items.length} loaded'),
        if (total != null && work.items.isEmpty && !work.hasMore) ...[
          if (work.failed == null && rateLimit == null)
            ReadNotice(
              icon: Icons.inbox_outlined,
              title: filtered
                  ? 'No matching work items'
                  : campaign != null ? 'No tracked work items' : 'No work items',
              message: campaign != null
                  ? 'There are no tracked work items matching this campaign and category.'
                  : filtered
                      ? 'No work items match the selected category and team.'
                      : 'The controller has not reported any work items.',
              action: filtered ? 'Clear filters' : 'Refresh',
              onAction: refresh == null
                  ? null
                  : (filtered ? clearFilters : refresh),
            ),
        ],
      ],
    );
  }

  Widget _countHeading(
    BuildContext context, {
    required int count,
    required WorkCampaign? campaign,
    required bool scopeTotal,
  }) {
    final style = Theme.of(context).textTheme.labelLarge;
    final items = '$count ${count == 1 ? 'item' : 'items'}';
    const key = ValueKey('work-count');
    if (campaign == null) return Text('$items, all time', key: key, style: style);
    final title = CampaignTitle(campaign.selector);
    final label = scopeTotal
        ? '$count ${count == 1 ? 'issue' : 'issues'} in scope'
        : items;
    return Semantics(
      key: key,
      header: true,
      container: true,
      excludeSemantics: true,
      label: '${title.spoken}, $label',
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [title, Text(label, style: style)],
      ),
    );
  }
}

class _FilterChoice extends StatelessWidget {
  const _FilterChoice({
    required this.filter,
    required this.label,
    required this.active,
    required this.onPressed,
  });

  final String filter, label;
  final bool active;
  final VoidCallback? onPressed;

  @override
  Widget build(BuildContext context) => FilterChip(
    key: ValueKey('work-$filter'),
    label: Text(label, semanticsLabel: 'Filter by $filter: $label'),
    selected: active,
    selectedColor: BlueHourRoles.of(context).accent,
    materialTapTargetSize: MaterialTapTargetSize.padded,
    visualDensity: VisualDensity.standard,
    onSelected: onPressed == null ? null : (_) => onPressed!(),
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

class _WorkDetailScreenState extends State<_WorkDetailScreen> {
  WorkItem? item;
  FactoryReadException? failure;
  bool busy = false;
  DateTime? lastRead;

  bool get eligible =>
      failure is! SignInRequired &&
      failure is! WorkItemGone &&
      failure is! ReadForbidden;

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
    } on SignInRequired catch (error) {
      if (mounted) {
        item = null;
        lastRead = null;
        failure = error;
      }
      onSignInRequired();
    } on FactoryReadException catch (error) {
      if (!mounted) return;
      failure = error;
      if (error is WorkItemGone || error is ReadForbidden) {
        item = null;
        lastRead = null;
      }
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
    child: ReadScaffold(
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
        if (current == null && (busy || (failure == null && rateLimit == null)))
          const ReadSkeleton(label: 'Reading work item', shape: ReadSkeletonShape.detail)
        else if (failure case ReadForbidden refusal)
          NotAllowedNotice(refusal)
        else if (failure is WorkItemGone)
          ReadNotice(
            icon: Icons.search_off,
            title: 'Work item no longer available',
            message: 'The controller no longer reports this item.',
            action: 'Go back',
            onAction: () => Navigator.pop(context),
          )
        else if (eligible && (failure != null || rateLimit != null))
          _ReadFailure(
            resource: 'Work item',
            cached: current != null,
            rateLimit: rateLimit,
            retry: retry,
          ),
        if (current != null) ...[
          if (lastRead case final time?)
            RelativeReadTime(time: time, clock: widget.client.now),
          ReadCard(
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Semantics(
                  header: true,
                  child: Text(
                    current.title,
                    style: Theme.of(context).textTheme.headlineSmall,
                  ),
                ),
                const SizedBox(height: 8),
                _WorkMetadata(current),
                _WorkStatus(current),
                if (current.waitingSummary case final summary?)
                  _DetailField('Waiting', summary),
                _DetailField('Owner', current.owner ?? 'Not reported'),
                if (current.ownerSlotId case final slot?)
                  TextButton.icon(
                    key: const ValueKey('watch-terminal'),
                    style: TextButton.styleFrom(
                      foregroundColor: Theme.of(context).colorScheme.primary,
                    ),
                    onPressed: () => openTerminalWatch(
                      context,
                      client: widget.client,
                      origin: widget.origin,
                      teamId: current.teamId,
                      slotId: slot,
                      memberName: current.owner,
                      onSignInRequired: widget.onSignInRequired,
                    ),
                    icon: const Icon(Icons.terminal_outlined),
                    label: const Text('Watch terminal'),
                  ),
                _DetailField('Team', '${current.teamName} · ${current.teamId}'),
              ],
            ),
          ),
        ],
      ],
    );
  }
}

class _WorkCard extends StatelessWidget {
  const _WorkCard({required this.item, required this.onTap});
  final WorkItem item;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    return ReadCard(
      actionKey: ValueKey('work-item-${item.id}'),
      onTap: onTap,
      padding: const EdgeInsets.fromLTRB(12, 0, 12, 8),
      header: Padding(
        padding: const EdgeInsets.fromLTRB(12, 2, 12, 0),
        child: _WorkMetadata(item),
      ),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Row(
            children: [
              Expanded(
                child: Text(item.title, style: theme.textTheme.titleMedium),
              ),
              const SizedBox(width: 8),
              const Icon(Icons.chevron_right, size: 20),
            ],
          ),
          const SizedBox(height: 4),
          _WorkStatus(item, includeContext: true),
        ],
      ),
    );
  }
}

class _WorkMetadata extends StatelessWidget {
  const _WorkMetadata(this.item);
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
    const numberStyle = TextStyle(fontFamily: 'monospace');
    final url = ref.url;
    if (url == null) {
      return Text(label, style: numberStyle, semanticsLabel: '$kind #$number');
    }
    final linkColor = Theme.of(context).colorScheme.primary;
    return ActionChip(
      avatar: Icon(Icons.open_in_new, size: 16, color: linkColor),
      label: Text(
        label,
        style: numberStyle.copyWith(color: linkColor),
        semanticsLabel: 'Open $kind #$number on GitHub',
      ),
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
      Text(
        item.repository ?? 'Repository not reported',
        semanticsLabel: 'Repository: ${item.repository ?? 'Not reported'}',
        style: Theme.of(context).textTheme.labelMedium,
      ),
      _reference(context, item.issue),
      if (item.pullRequest case final pr?)
        _reference(context, pr, isPullRequest: true),
    ],
  );
}

class _WorkStatus extends StatelessWidget {
  const _WorkStatus(this.item, {this.includeContext = false});
  final WorkItem item;
  final bool includeContext;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final label = _stateLabel(item);
    // A category a newer controller added shows as Unknown. The raw value stays on the item.
    final category = workCategoryLabels[item.category] ?? workCategoryLabels['unknown']!;
    final (icon, tone) = switch (item.category) {
      'active' => (Icons.play_circle_outline, ChipTone.success),
      'finished' => (Icons.check_circle_outline, ChipTone.success),
      'attention' => (Icons.error_outline, ChipTone.warning),
      'review' => (Icons.rate_review_outlined, ChipTone.warning),
      'queued' => (Icons.schedule, ChipTone.quiet),
      'split' => (Icons.call_split, ChipTone.quiet),
      'waiting' => (Icons.hourglass_empty, ChipTone.quiet),
      'deferred' => (Icons.event_repeat, ChipTone.quiet),
      _ => (Icons.help_outline, ChipTone.quiet),
    };
    final state = label ?? 'Unknown state';
    final secondary = theme.textTheme.bodyMedium!.copyWith(
      color: theme.colorScheme.onSurfaceVariant,
    );
    return Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        Wrap(
          spacing: 10,
          runSpacing: 4,
          crossAxisAlignment: WrapCrossAlignment.center,
          children: [
            Semantics(
              label: 'State: $state',
              excludeSemantics: true,
              child: StatusChip(
                label: state,
                icon: label == null ? Icons.help_outline : icon,
                tone: label == null ? ChipTone.quiet : tone,
              ),
            ),
            if (includeContext) ...[
              if (item.waitingSummary case final reason?)
                Text(reason, style: theme.textTheme.bodyMedium),
              Text(
                'Owner: ${item.owner ?? 'Not reported'}',
                style: theme.textTheme.bodySmall,
              ),
            ],
            if (category != state)
              Text('Category: $category', style: secondary),
          ],
        ),
        if (label == null)
          Text(
            'Reported state: ${item.state}',
            style: theme.textTheme.bodySmall!.copyWith(color: secondary.color),
          ),
      ],
    );
  }
}

class _DetailField extends StatelessWidget {
  const _DetailField(this.label, this.value);
  final String label;
  final String value;

  @override
  Widget build(BuildContext context) => Semantics(
    label: '$label: $value',
    excludeSemantics: true,
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const Divider(),
        Text(label, style: Theme.of(context).textTheme.labelMedium),
        Text(value, style: Theme.of(context).textTheme.bodyMedium),
        const SizedBox(height: 4),
      ],
    ),
  );
}

class _ReadFailure extends StatelessWidget {
  const _ReadFailure({
    required this.resource,
    required this.cached,
    required this.rateLimit,
    required this.retry,
  });

  final String resource;
  final bool cached;
  final String? rateLimit;
  final VoidCallback? retry;

  @override
  Widget build(BuildContext context) {
    if (cached) {
      return ReadStaleBanner(
        message: rateLimit == null
            ? 'Stale · refresh failed'
            : 'Stale · refresh paused. $rateLimit',
        onRetry: retry,
      );
    }
    return ReadNotice(
      icon: Icons.cloud_off_outlined,
      title: '$resource unavailable',
      message: rateLimit ?? 'Check the controller connection, then retry.',
      action: 'Retry',
      onAction: retry,
      primaryAction: true,
    );
  }
}
