import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'campaign_headline.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'read_components.dart';
import 'read_scaffold.dart';
import 'relative_time.dart';
import 'terminal_screen.dart';
import 'visible_refresh.dart';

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
          heading: _TeamHeading(team),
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
        (context) => _TeamReadPage<TeamSummary>(
          title: 'Supervisor',
          resource: 'team summary',
          refreshKey: 'team-detail-refresh',
          listKey: 'team-detail',
          unavailable: 'Team summary unavailable',
          onSignInRequired: onSignInRequired,
          client: client,
          origin: origin,
          read: () => client.teamSummary(origin, team.id),
          heading: Column(
            crossAxisAlignment: CrossAxisAlignment.stretch,
            children: [
              _TeamHeading(team),
              _TeamRow(
                rowKey: const ValueKey('open-team-members'),
                title: 'Team members',
                selected: false,
                opensDetail: true,
                onTap: () => _openMembers(context, team),
              ),
            ],
          ),
          content: (value, _) => SliverToBoxAdapter(
            child: value == null
                ? null
                : Column(
                    crossAxisAlignment: CrossAxisAlignment.stretch,
                    children: [
                      if (value.activeCampaign case final progress?)
                        CampaignHeadline(progress: progress),
                      _SupervisorDetails(observation: value.supervisor),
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
                detail: 'Team #${team.id}',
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

class _TeamRow extends StatelessWidget {
  const _TeamRow({
    required this.rowKey,
    required this.title,
    this.detail,
    required this.selected,
    this.opensDetail = false,
    required this.onTap,
  });

  final Key rowKey;
  final String title;
  final String? detail;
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
                  if (detail case final text?)
                    Text(
                      text,
                      style: theme.textTheme.bodyMedium!.copyWith(
                        color: supportingInk,
                      ),
                    ),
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
  });

  final String title, resource, refreshKey, listKey, unavailable;
  final VoidCallback onSignInRequired;
  final FactoryClient client;
  final Uri origin;
  final Future<T> Function() read;
  final Widget Function(T?, VoidCallback?) content;
  final Widget? heading;

  @override
  State<_TeamReadPage<T>> createState() => _TeamReadPageState<T>();
}

class _TeamReadPageState<T extends Object> extends State<_TeamReadPage<T>> {
  T? value;
  DateTime? lastRead;
  FactoryReadException? failure;
  bool busy = false;

  bool get eligible => failure is! SignInRequired && failure is! UnknownTeam;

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
      if (error is UnknownTeam) {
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
        title: widget.title,
        refreshTooltip: 'Refresh ${widget.resource}',
        refreshKey: widget.refreshKey,
        client: widget.client,
        origin: widget.origin,
        canRead: eligible && !busy,
        body: (context, refresh, rateLimit) {
          if (error is SignInRequired) return const SizedBox.shrink();
          return CustomScrollView(
            key: ValueKey(widget.listKey),
            physics: const AlwaysScrollableScrollPhysics(),
            slivers: [
              SliverPadding(
                padding: const EdgeInsets.fromLTRB(20, 8, 20, 32),
                sliver: SliverMainAxisGroup(
                  slivers: [
                    if (widget.heading case final heading?)
                      SliverToBoxAdapter(child: heading),
                    if (value == null && error == null)
                      SliverToBoxAdapter(
                        child: ReadSkeleton(
                          label: 'Loading ${widget.resource}',
                        ),
                      ),
                    if (error != null)
                      SliverToBoxAdapter(
                        child: ReadNotice(
                          icon: error is UnknownTeam
                              ? Icons.group_off_outlined
                              : Icons.cloud_off_outlined,
                          title: error is UnknownTeam
                              ? 'Team no longer available'
                              : value == null
                              ? widget.unavailable
                              : 'Stale · refresh failed',
                          message: error is UnknownTeam
                              ? 'Go back to Teams to choose another team.'
                              : rateLimit ??
                                    'Check the controller connection, then refresh.',
                          action: refresh == null ? null : 'Retry',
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

String _localTime(DateTime time) {
  final local = time.toLocal();
  final stamp = localStamp(local);
  final minutes = local.timeZoneOffset.inMinutes;
  String pad(int n) => n.toString().padLeft(2, '0');
  return '$stamp UTC${minutes < 0 ? '-' : '+'}'
      '${pad(minutes.abs() ~/ 60)}:${pad(minutes.abs() % 60)}';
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
      final model = member.model ?? 'Unknown';
      final effort = member.effort ?? 'Unknown';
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
                Text(name, style: Theme.of(context).textTheme.titleMedium),
                Text('Role: $role'),
                const Divider(),
                Text('Harness: $harness'),
                Text('Model: $model'),
                Text('Effort: $effort'),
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

class _SupervisorDetails extends StatelessWidget {
  const _SupervisorDetails({required this.observation});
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
                  style: Theme.of(context).textTheme.labelLarge,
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
              _reportedText(o.actorName, 'Name not reported'),
              detail: 'Actor #${o.actorId}',
            ),
            _Field.time('Last check-in', o.checkedAt),
            _Field.time('Next check due', o.nextCheckAt),
          ],
          if (o.status != 'none')
            _Field('Last report', _reportedText(o.note, 'No report provided')),
        ],
      ),
    );
  }

  static String _reportedText(String? value, String missing) =>
      value == null || value.trim().isEmpty ? missing : value;
}

class _Field extends StatelessWidget {
  const _Field(this.label, this.value, {this.detail, this.absoluteTime});

  factory _Field.time(String label, DateTime? time) => time == null
      ? _Field(label, 'Not reported')
      : _Field(
          label,
          '${localStamp(time)} (local)',
          absoluteTime: _localTime(time),
        );
  final String label, value;
  final String? detail, absoluteTime;

  @override
  Widget build(BuildContext context) {
    final field = MergeSemantics(
      child: Column(
        crossAxisAlignment: CrossAxisAlignment.start,
        children: [
          const Divider(),
          Text(label, style: Theme.of(context).textTheme.labelLarge),
          Text(
            value,
            semanticsLabel: absoluteTime,
            style: Theme.of(context).textTheme.bodyLarge,
          ),
          if (detail case final text?) Text(text),
        ],
      ),
    );
    final absolute = absoluteTime;
    return absolute == null
        ? field
        : Tooltip(message: absolute, excludeFromSemantics: true, child: field);
  }
}
