import 'package:flutter/material.dart';

import 'attention_preview.dart';
import 'blue_hour.dart';
import 'campaign_headline.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'read_components.dart';
import 'read_scaffold.dart';
import 'relative_time.dart';
import 'supervisor_actions.dart';
import 'supervisor_card.dart';
import 'supervisor_launch.dart';
import 'supervisor_screen.dart';
import 'terminal_screen.dart';
import 'visible_refresh.dart';
import 'work_screens.dart' show openWorkItem;

/// A null route result cancels; a selection with no team clears the filter.
class TeamSelection {
  const TeamSelection(this.team);
  final TeamPreset? team;
}

class TeamsScreen extends StatelessWidget {
  const TeamsScreen({
    super.key,
    required this.client,
    required this.origin,
    required this.onSignInRequired,
    this.pickTeam = false,
    this.selectedTeamId,
  });

  final FactoryClient client;
  final Uri origin;
  final VoidCallback onSignInRequired;
  final bool pickTeam;
  final int? selectedTeamId;

  void _openMembers(BuildContext context, TeamPreset team) {
    Navigator.of(context).push<void>(
      mobileRoute(
        context,
        (context) => _TeamReadPage<List<TeamMember>>(
          title: 'Team members',
          resource: 'team members',
          refreshKey: 'team-members-refresh',
          listKey: 'team-members',
          unavailable: 'Team members unavailable',
          onSignInRequired: onSignInRequired,
          client: client,
          origin: origin,
          read: () => client.teamMembers(origin, team.id),
          heading: (_, _) => _TeamHeading(team),
          content: (members, refresh) => _memberList(
            members,
            refresh,
            (slotId, name) => openTerminalWatch(
              context,
              client: client,
              origin: origin,
              teamId: team.id,
              slotId: slotId,
              memberName: name,
              onSignInRequired: onSignInRequired,
            ),
          ),
        ),
      ),
    );
  }

  void _select(BuildContext context, TeamPreset team) {
    if (pickTeam) {
      Navigator.pop(context, TeamSelection(team));
      return;
    }
    Navigator.of(context).push<void>(
      mobileRoute(
        context,
        (context) => _TeamReadPage<({TeamSummary summary, SupervisorLook session})>(
          title: team.name,
          skeletonShape: ReadSkeletonShape.detail,
          resource: 'team summary',
          refreshKey: 'team-detail-refresh',
          listKey: 'team-detail',
          unavailable: 'Team summary unavailable',
          onSignInRequired: onSignInRequired,
          client: client,
          origin: origin,
          read: () async => (
            summary: await client.teamSummary(origin, team.id),
            session: await lookAtSupervisor(client, origin, team.id),
          ),
          heading: (value, blocked) => Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              Text(
                'Team #${team.id}',
                style: Theme.of(context).textTheme.labelMedium,
              ),
              const SizedBox(height: 8),
              if (value != null || blocked)
                _TeamAttention(
                  team: team,
                  preview:
                      value?.summary.attentionPreview ??
                      AttentionPreview.unknown,
                  blocked: blocked && value != null,
                  clock: client.now,
                  onOpenItem: (id) => openWorkItem(
                    context,
                    client: client,
                    origin: origin,
                    id: id,
                    onSignInRequired: onSignInRequired,
                  ),
                ),
              _TeamRow(
                rowKey: const ValueKey('open-team-members'),
                title: 'Team members',
                selected: false,
                opensDetail: true,
                onTap: () => _openMembers(context, team),
              ),
            ],
          ),
          content: (value, refresh) => SliverToBoxAdapter(
            child: value == null
                ? null
                : Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      if (value.summary.activeCampaign case final progress?)
                        CampaignHeadline(progress: progress),
                      _SupervisorDetails(
                        observation: value.summary.supervisor,
                        clock: client.now,
                      ),
                      const SizedBox(height: 10),
                      SupervisorCard(
                        look: value.session,
                        onWatch: (session) => openSupervisorWatch(
                          context,
                          client: client,
                          origin: origin,
                          session: session,
                          onSignInRequired: onSignInRequired,
                        ),
                        actions: (session) => SupervisorActions(
                          // A restart makes a new session of the same actor.
                          key: ValueKey(session.actorId),
                          session: session,
                          client: client,
                          origin: origin,
                          onChanged: refresh,
                          onSignInRequired: onSignInRequired,
                        ),
                      ),
                      SupervisorLaunchButton(
                        client: client,
                        origin: origin,
                        teamId: team.id,
                        session: value.session.session,
                        onChanged: refresh,
                        onSignInRequired: onSignInRequired,
                      ),
                    ],
                  ),
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => _TeamReadPage<List<TeamPreset>>(
    key: ValueKey((client, origin, pickTeam)),
    title: pickTeam ? 'Filter by team' : 'Teams',
    resource: 'teams',
    refreshKey: 'teams-refresh',
    listKey: 'teams-roster',
    unavailable: 'Team roster unavailable',
    onSignInRequired: onSignInRequired,
    client: client,
    origin: origin,
    read: () => client.teams(origin),
    content: (teams, refresh) => SliverMainAxisGroup(
      slivers: [
        if (pickTeam)
          SliverToBoxAdapter(
            child: _TeamRow(
              rowKey: const ValueKey('team-all'),
              title: 'All teams',
              selected: selectedTeamId == null,
              onTap: () => Navigator.pop(context, const TeamSelection(null)),
            ),
          ),
        if (teams != null && teams.isEmpty)
          SliverToBoxAdapter(
            child: ReadNotice(
              icon: Icons.groups_outlined,
              title: 'No saved teams',
              message: 'No team presets were found on this controller.',
              action: refresh == null ? null : 'Refresh',
              onAction: refresh,
            ),
          ),
        if (teams != null)
          SliverList.builder(
            itemCount: teams.length,
            itemBuilder: (context, index) {
              final team = teams[index];
              return _TeamRow(
                rowKey: ValueKey('team-${team.id}'),
                title: team.name,
                team: team,
                selected: pickTeam && selectedTeamId == team.id,
                opensDetail: !pickTeam,
                onTap: () => _select(context, team),
              );
            },
          ),
      ],
    ),
  );
}

// A team-only reason has no item to open. Reveal its source and evidence
// window on this route, without another request or a trip back to the roster.
class _TeamAttention extends StatefulWidget {
  const _TeamAttention({
    required this.team,
    required this.preview,
    required this.blocked,
    required this.clock,
    required this.onOpenItem,
  });

  final TeamPreset team;
  final AttentionPreview preview;
  final bool blocked;
  final DateTime Function() clock;
  final ValueChanged<int> onOpenItem;

  @override
  State<_TeamAttention> createState() => _TeamAttentionState();
}

class _TeamAttentionState extends State<_TeamAttention> {
  final _anchor = GlobalKey();
  AttentionReason? _selected;

  void _open(AttentionReason reason) {
    final until = widget.preview.validUntil;
    if (widget.blocked || until == null || !widget.clock().isBefore(until)) {
      return;
    }
    if (reason.workItemId case final id?) {
      widget.onOpenItem(id);
      return;
    }
    setState(() => _selected = reason);
    WidgetsBinding.instance.addPostFrameCallback((_) {
      final anchor = _anchor.currentContext;
      if (anchor != null) Scrollable.ensureVisible(anchor);
    });
  }

  Widget _section(bool fresh) {
    final preview = widget.preview;
    final reason = _selected;
    final until = preview.validUntil;
    return Padding(
      padding: const EdgeInsets.only(bottom: 12),
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          AttentionSection(
            preview: until == null ? AttentionPreview.unknown : preview,
            fresh: fresh,
            onOpen: _open,
          ),
          if (fresh && until != null && reason != null && preview.rows.contains(reason)) ...[
            const SizedBox(height: 8),
            ReadNotice(
              key: _anchor,
              icon: Icons.groups_outlined,
              title: '${widget.team.name} · Team #${widget.team.id}',
              message: '${reason.label}\nSummary valid until ${compactLocalTime(context, until)} (local).',
              action: 'Hide detail',
              onAction: () => setState(() => _selected = null),
            ),
          ],
        ],
      ),
    );
  }

  @override
  Widget build(BuildContext context) {
    if (widget.blocked) return _section(false);
    final until = widget.preview.validUntil;
    // Missing evidence of a validity window is incomplete, not an all-clear.
    if (until == null) return _section(true);
    return ReadAgeClock(
      time: until,
      clock: widget.clock,
      builder: (_, now) => _section(now.isBefore(until)),
    );
  }
}

class _TeamRow extends StatelessWidget {
  const _TeamRow({
    required this.rowKey,
    required this.title,
    this.team,
    required this.selected,
    this.opensDetail = false,
    required this.onTap,
  });

  final Key rowKey;
  final String title;
  final TeamPreset? team;
  final bool selected, opensDetail;
  final VoidCallback onTap;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final selectedInk = selected ? BlueHourRoles.of(context).onAccent : null;
    final supportingInk = selectedInk ?? theme.colorScheme.onSurfaceVariant;
    return Padding(
      padding: const EdgeInsets.only(bottom: 10),
      child: ReadCard(
        key: rowKey,
        selected: selected,
        onTap: onTap,
        child: Row(
          children: [
            Expanded(
              child: Column(
                crossAxisAlignment: CrossAxisAlignment.start,
                children: [
                  Text(
                    title,
                    style: theme.textTheme.titleMedium!.copyWith(
                      color: selectedInk,
                    ),
                  ),
                  if (team case final preset?) ...[
                    Text(
                      'Team #${preset.id}',
                      style: theme.textTheme.labelMedium!.copyWith(color: supportingInk),
                    ),
                    const SizedBox(height: 4),
                    Text(
                      [
                        switch (preset.autonomyEnabled) {
                          true => 'Autonomy on',
                          false => 'Autonomy off',
                          null => 'Autonomy unknown',
                        },
                        switch (preset.dispatchPaused) {
                          true => 'Dispatch paused',
                          false => 'Dispatch not paused',
                          null => 'Pause status unknown',
                        },
                        switch (preset.memberCount) {
                          null => 'Member count unknown',
                          1 => '1 member',
                          final n => '$n members',
                        },
                      ].join(' · '),
                      style: theme.textTheme.bodyMedium!.copyWith(color: selectedInk),
                    ),
                    if (preset.description case final description?)
                      Text(
                        description,
                        maxLines: 1,
                        overflow: TextOverflow.ellipsis,
                        style: theme.textTheme.bodyMedium!.copyWith(color: supportingInk),
                      ),
                  ],
                ],
              ),
            ),
            if (selected || opensDetail) ...[
              const SizedBox(width: 8),
              Icon(
                selected ? Icons.check : Icons.chevron_right,
                size: 20,
                color: supportingInk,
              ),
            ],
          ],
        ),
      ),
    );
  }
}

// Each detail route owns exactly one team's read and last successful value.
// A popped route cannot deliver a summary to the next selection, while a 401
// must still reach the origin-scoped sign-in callback after a pop.
class _TeamReadPage<T extends Object> extends StatefulWidget {
  const _TeamReadPage({
    super.key,
    required this.title,
    required this.resource,
    required this.refreshKey,
    required this.listKey,
    required this.unavailable,
    required this.onSignInRequired,
    required this.client,
    required this.origin,
    required this.read,
    required this.content,
    this.heading,
    this.skeletonShape = ReadSkeletonShape.list,
  });

  final String title, resource, refreshKey, listKey, unavailable;
  final VoidCallback onSignInRequired;
  final FactoryClient client;
  final Uri origin;
  final Future<T> Function() read;
  final Widget Function(T?, VoidCallback?) content;
  final Widget Function(T?, bool blocked)? heading;
  final ReadSkeletonShape skeletonShape;

  @override
  State<_TeamReadPage<T>> createState() => _TeamReadPageState<T>();
}

class _TeamReadPageState<T extends Object> extends State<_TeamReadPage<T>> {
  T? value;
  DateTime? lastRead;
  FactoryReadException? failure;
  bool busy = false;

  bool get eligible =>
      failure is! SignInRequired &&
      failure is! UnknownTeam &&
      failure is! ReadForbidden;

  Future<void> refresh() async {
    if (busy || !eligible) return;
    final onSignInRequired = widget.onSignInRequired;
    setState(() => busy = true);
    try {
      final next = await widget.read();
      if (!mounted) return;
      value = next;
      lastRead = widget.client.now();
      failure = null;
    } on SignInRequired catch (error) {
      if (mounted) {
        value = null;
        lastRead = null;
        failure = error;
      }
      onSignInRequired();
    } on FactoryReadException catch (error) {
      if (!mounted) return;
      failure = error;
      if (error is UnknownTeam || error is ReadForbidden) {
        value = null;
        lastRead = null;
      }
    } finally {
      if (mounted) setState(() => busy = false);
    }
  }

  @override
  Widget build(BuildContext context) {
    final error = failure;
    return VisibleRefresh(
      scope: (widget.client, widget.origin),
      now: widget.client.now,
      retryIn: () => widget.client.retryIn(widget.origin),
      onRefresh: refresh,
      enabled: eligible,
      child: ReadScaffold(
        title: error is SignInRequired || error is UnknownTeam ? 'Teams' : widget.title,
        refreshTooltip: 'Refresh ${widget.resource}',
        refreshKey: widget.refreshKey,
        client: widget.client,
        origin: widget.origin,
        canRead: eligible && !busy,
        body: (context, refresh, rateLimit) {
          if (error is SignInRequired) return const SizedBox.shrink();
          final blocked = error != null || rateLimit != null;
          return CustomScrollView(
            key: ValueKey(widget.listKey),
            physics: const AlwaysScrollableScrollPhysics(),
            slivers: [
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(20, 8, 20, 32),
                sliver: SliverMainAxisGroup(
                  slivers: [
                    if (value == null && !blocked)
                      SliverToBoxAdapter(
                        child: ReadSkeleton(
                          label: 'Loading ${widget.resource}',
                          shape: widget.skeletonShape,
                        ),
                      ),
                    if (error is ReadForbidden)
                      SliverToBoxAdapter(child: NotAllowedNotice(error))
                    else if (blocked && value != null)
                      SliverToBoxAdapter(
                        child: ReadStaleBanner(
                          message: rateLimit == null ? 'Stale · refresh failed' : 'Stale · $rateLimit',
                          onRetry: refresh,
                        ),
                      )
                    else if (blocked)
                      SliverToBoxAdapter(
                        child: ReadNotice(
                          icon: error is UnknownTeam
                              ? Icons.group_off_outlined
                              : Icons.cloud_off_outlined,
                          title: error is UnknownTeam
                              ? 'Team no longer available'
                              : rateLimit != null
                              ? 'Reads paused'
                              : widget.unavailable,
                          message: error is UnknownTeam
                              ? 'Go back to Teams to choose another team.'
                              : rateLimit ??
                                    'Check the controller connection, then refresh.',
                          action: error is UnknownTeam ? null : 'Retry',
                          primaryAction: true,
                          onAction: refresh,
                        ),
                      ),
                    if (lastRead case final time?)
                      SliverToBoxAdapter(
                        child: RelativeReadTime(
                          time: time,
                          clock: widget.client.now,
                        ),
                      ),
                    if (widget.heading case final heading? when error is! UnknownTeam)
                      SliverToBoxAdapter(
                        child: heading(value, blocked && error is! ReadForbidden),
                      ),
                    widget.content(value, error == null ? refresh : null),
                  ],
                ),
              ),
            ],
          );
        },
      ),
    );
  }
}

class _TeamHeading extends StatelessWidget {
  const _TeamHeading(this.team);
  final TeamPreset team;

  @override
  Widget build(BuildContext context) => Padding(
    padding: const EdgeInsets.only(bottom: 8),
    child: Semantics(
      header: true,
      container: true,
      excludeSemantics: true,
      label: '${team.name}\nTeam #${team.id}',
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          Text(
            team.name,
            key: const ValueKey('team-detail-name'),
            style: Theme.of(context).textTheme.headlineMedium,
          ),
          Text('Team #${team.id}'),
        ],
      ),
    ),
  );
}

Widget _memberList(
  List<TeamMember>? members,
  VoidCallback? refresh,
  void Function(int, String?) watch,
) {
  if (members == null) return const SliverToBoxAdapter();
  if (members.isEmpty) {
    return SliverToBoxAdapter(
      child: ReadNotice(
        icon: Icons.group_outlined,
        title: 'No team members',
        message: 'This team has no members.',
        action: refresh == null ? null : 'Refresh',
        onAction: refresh,
      ),
    );
  }
  return SliverList.builder(
    itemCount: members.length,
    itemBuilder: (context, index) {
      final member = members[index];
      final name = member.name ?? 'Unknown';
      final role = member.role ?? 'Unknown';
      final harness = member.harness ?? 'Unknown';
      final model = member.model ?? 'Not reported';
      final effort = member.effort ?? 'Not reported';
      final slotId = member.slotId;
      final theme = Theme.of(context);
      return Padding(
        padding: const EdgeInsets.only(bottom: 10),
        child: ReadCard(
          actionKey: slotId == null
              ? null
              : ValueKey('watch-member-terminal-$slotId'),
          onTap: slotId == null ? null : () => watch(slotId, member.name),
          child: Semantics(
            container: slotId == null,
            excludeSemantics: true,
            label:
                'Name: $name\nRole: $role\nHarness: $harness\nModel: $model\nEffort: $effort',
            hint: slotId == null ? null : 'Watch read-only terminal',
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.stretch,
              children: [
                Text(
                  name,
                  style: theme.textTheme.titleMedium?.copyWith(
                    color: member.name == null ? theme.colorScheme.onSurfaceVariant : null,
                  ),
                ),
                _MemberField('Role', role, missing: member.role == null),
                const Divider(),
                Text('Runtime', style: theme.textTheme.labelMedium),
                _MemberField('Harness', harness, missing: member.harness == null),
                _MemberField('Model', model, missing: member.model == null),
                _MemberField('Effort', effort, missing: member.effort == null),
                if (slotId != null) ...[
                  const SizedBox(height: 8),
                  Row(
                    children: [
                      Icon(
                        Icons.terminal_outlined,
                        size: 20,
                        color: theme.colorScheme.primary,
                      ),
                      const SizedBox(width: 8),
                      Flexible(
                        child: Text(
                          'Watch terminal',
                          style: theme.textTheme.labelLarge?.copyWith(
                            color: theme.colorScheme.primary,
                          ),
                        ),
                      ),
                    ],
                  ),
                ],
              ],
            ),
          ),
        ),
      );
    },
  );
}

class _MemberField extends StatelessWidget {
  const _MemberField(this.label, this.value, {required this.missing});

  final String label, value;
  final bool missing;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final muted = theme.colorScheme.onSurfaceVariant;
    return Text.rich(
      TextSpan(
        children: [
          TextSpan(
            text: '$label: ',
            style: theme.textTheme.labelMedium?.copyWith(color: muted),
          ),
          TextSpan(
            text: value,
            style: theme.textTheme.bodyMedium?.copyWith(color: missing ? muted : null),
          ),
        ],
      ),
    );
  }
}

class _SupervisorDetails extends StatelessWidget {
  const _SupervisorDetails({required this.observation, required this.clock});
  final DateTime Function() clock;
  final SupervisorObservation? observation;

  @override
  Widget build(BuildContext context) {
    final o = observation;
    if (o == null) {
      return const ReadNotice(
        icon: Icons.info_outline,
        title: 'No Supervisor observation reported',
        message: 'The controller did not report this team’s Supervisor state.',
      );
    }
    final (status, icon, tone) = switch (o.status) {
      'none' => (
        'No Supervisor bound',
        Icons.person_off_outlined,
        ChipTone.quiet,
      ),
      'healthy' => (
        'Check-in: Healthy',
        Icons.check_circle_outline,
        ChipTone.success,
      ),
      'late' => ('Check-in: Late', Icons.schedule_outlined, ChipTone.warning),
      'absent' when o.checkedAt == null => (
        'No check-in recorded',
        Icons.event_note_outlined,
        ChipTone.warning,
      ),
      'absent' when o.nextCheckAt == null => (
        'No next check-in reported',
        Icons.event_outlined,
        ChipTone.warning,
      ),
      'absent' => (
        'Missed check-in',
        Icons.warning_amber_outlined,
        ChipTone.warning,
      ),
      _ => ('Unknown Supervisor state', Icons.help_outline, ChipTone.quiet),
    };
    return ReadCard(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.stretch,
        children: [
          Semantics(
            container: true,
            excludeSemantics: true,
            label:
                'Supervisor health: $status${o.overdue ? '\nSupervisor check-in overdue' : ''}',
            child: Column(
              crossAxisAlignment: CrossAxisAlignment.start,
              children: [
                Text(
                  'Supervisor health',
                  style: Theme.of(context).textTheme.labelMedium,
                ),
                const SizedBox(height: 6),
                StatusChip(label: status, icon: icon, tone: tone),
                if (o.overdue) const Text('Supervisor check-in overdue'),
              ],
            ),
          ),
          if (o.actorId != null) ...[
            _Field(
              'Bound actor',
              o.actorName,
              missing: 'Name not reported',
              detail: 'Actor #${o.actorId}',
            ),
            _Field.time('Last check-in', o.checkedAt, clock),
            _Field.time('Next check due', o.nextCheckAt, clock),
          ],
          if (o.status != 'none')
            _Field('Last report', o.note, missing: 'No report provided'),
        ],
      ),
    );
  }
}

class _Field extends StatelessWidget {
  const _Field(this.label, this.value, {required this.missing, this.detail}) : event = null;

  _Field.time(this.label, DateTime? time, DateTime Function() clock)
    : value = null,
      missing = 'Not reported',
      detail = null,
      event = time == null ? null : RelativeEventTime(time: time, clock: clock);

  final String label, missing;
  final String? value, detail;
  final Widget? event;

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final reported = value?.trim().isNotEmpty == true;
    return MergeSemantics(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Divider(),
          Text(label, style: theme.textTheme.labelMedium),
          event ?? Text(
            reported ? value! : missing,
            style: theme.textTheme.bodyMedium?.copyWith(
              color: reported ? null : theme.colorScheme.onSurfaceVariant,
            ),
          ),
          if (detail case final text?) Text(text),
        ],
      ),
    );
  }
}
