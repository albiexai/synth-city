import 'dart:async';

import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'factory_client.dart';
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

  void _select(BuildContext context, TeamPreset team) {
    if (pickTeam) {
      Navigator.pop(context, TeamSelection(team));
      return;
    }
    Navigator.of(context).push<void>(
      MaterialPageRoute(
        builder: (_) => _TeamReadPage<TeamSummary>(
          title: 'Supervisor',
          refreshLabel: 'Refresh team summary',
          refreshKey: 'team-detail-refresh',
          listKey: 'team-detail',
          unavailable: 'Team summary unavailable',
          onSignInRequired: onSignInRequired,
          client: client,
          origin: origin,
          read: () => client.teamSummary(origin, team.id),
          heading: _TeamHeading(team),
          content: (value) => SliverToBoxAdapter(
            child: value == null
                ? null
                : _SupervisorDetails(observation: value.supervisor),
          ),
        ),
      ),
    );
  }

  @override
  Widget build(BuildContext context) => _TeamReadPage<List<TeamPreset>>(
    key: ValueKey((client, origin, pickTeam)),
    title: pickTeam ? 'Filter by team' : 'Teams',
    refreshLabel: 'Refresh teams',
    refreshKey: 'teams-refresh',
    listKey: 'teams-roster',
    unavailable: 'Team roster unavailable',
    onSignInRequired: onSignInRequired,
    client: client,
    origin: origin,
    read: () => client.teams(origin),
    content: (teams) => SliverMainAxisGroup(
      slivers: [
        if (pickTeam)
          SliverToBoxAdapter(
            child: ListTile(
              key: const ValueKey('team-all'),
              title: const Text('All teams'),
              selected: selectedTeamId == null,
              selectedTileColor: BlueHourRoles.of(context).accent,
              selectedColor: BlueHourRoles.of(context).onAccent,
              trailing: selectedTeamId == null ? const Icon(Icons.check) : null,
              onTap: () => Navigator.pop(context, const TeamSelection(null)),
            ),
          ),
        if (teams != null && teams.isEmpty)
          const SliverToBoxAdapter(
            child: _Inset(child: Text('No saved teams')),
          ),
        if (teams != null)
          SliverList.builder(
            itemCount: teams.length,
            itemBuilder: (context, index) {
              final team = teams[index];
              final selected = pickTeam && selectedTeamId == team.id;
              return ListTile(
                key: ValueKey('team-${team.id}'),
                contentPadding: const EdgeInsets.symmetric(horizontal: 20),
                title: Text(team.name),
                subtitle: Text('Team #${team.id}'),
                selected: selected,
                selectedTileColor: BlueHourRoles.of(context).accent,
                selectedColor: BlueHourRoles.of(context).onAccent,
                trailing: !pickTeam
                    ? const Icon(Icons.chevron_right)
                    : selected
                    ? const Icon(Icons.check)
                    : null,
                onTap: () => _select(context, team),
              );
            },
          ),
      ],
    ),
  );
}

// Each detail route owns exactly one team's read and last successful value.
// A popped route cannot deliver a summary to the next selection, while a 401
// must still reach the origin-scoped sign-in callback after a pop.
class _TeamReadPage<T extends Object> extends StatefulWidget {
  const _TeamReadPage({
    super.key,
    required this.title,
    required this.refreshLabel,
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

  final String title, refreshLabel, refreshKey, listKey, unavailable;
  final VoidCallback onSignInRequired;
  final FactoryClient client;
  final Uri origin;
  final Future<T> Function() read;
  final Widget Function(T?) content;
  final Widget? heading;

  @override
  State<_TeamReadPage<T>> createState() => _TeamReadPageState<T>();
}

class _TeamReadPageState<T extends Object> extends State<_TeamReadPage<T>> {
  T? value;
  DateTime? lastRead;
  FactoryReadException? failure;
  Timer? retryTimer;
  bool busy = false;

  bool get eligible => failure is! SignInRequired && failure is! UnknownTeam;

  @override
  void dispose() {
    retryTimer?.cancel();
    super.dispose();
  }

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
    final remaining = widget.client.retryIn(widget.origin);
    final limited = remaining > Duration.zero;
    final current = ModalRoute.isCurrentOf(context) ?? true;
    if (eligible && current && limited) {
      // Repaint the toolbar at expiry. Only VisibleRefresh initiates a read.
      retryTimer ??= Timer(remaining, () => setState(() => retryTimer = null));
    }
    final canRefresh = eligible && current && !busy && !limited;
    return VisibleRefresh(
      scope: (widget.client, widget.origin),
      now: widget.client.now,
      retryIn: () => widget.client.retryIn(widget.origin),
      onRefresh: refresh,
      enabled: eligible,
      child: Builder(
        builder: (context) => Scaffold(
          appBar: AppBar(
            title: Text(widget.title),
            actions: [
              IconButton(
                key: ValueKey(widget.refreshKey),
                tooltip: widget.refreshLabel,
                icon: const Icon(Icons.refresh),
                onPressed: canRefresh
                    ? () => VisibleRefresh.manual(context)
                    : null,
              ),
            ],
          ),
          body: error is SignInRequired
              ? const SizedBox.shrink()
              : SafeArea(
                  child: Align(
                    alignment: Alignment.topCenter,
                    child: ConstrainedBox(
                      constraints: const BoxConstraints(maxWidth: 640),
                      child: RefreshIndicator(
                        onRefresh: () => VisibleRefresh.manual(context),
                        child: CustomScrollView(
                          key: ValueKey(widget.listKey),
                          physics: const AlwaysScrollableScrollPhysics(),
                          slivers: [
                            if (widget.heading case final heading?)
                              SliverToBoxAdapter(child: heading),
                            if (busy)
                              SliverToBoxAdapter(
                                child: LinearProgressIndicator(
                                  semanticsLabel: widget.refreshLabel,
                                ),
                              ),
                            if (error != null || lastRead != null)
                              SliverToBoxAdapter(
                                child: _Inset(
                                  child: Column(
                                    crossAxisAlignment:
                                        CrossAxisAlignment.start,
                                    children: [
                                      if (error != null) ...[
                                        Semantics(
                                          liveRegion: true,
                                          child: Text(
                                            error is UnknownTeam
                                                ? 'Team no longer available'
                                                : value == null
                                                ? widget.unavailable
                                                : 'Stale · refresh failed',
                                            style: Theme.of(
                                              context,
                                            ).textTheme.titleMedium,
                                          ),
                                        ),
                                        Text(switch (error) {
                                          UnknownTeam() =>
                                            'Go back to Teams to choose another team.',
                                          FactoryRateLimited() when limited =>
                                            'Rate limited. Try again at ${_localTime(error.retryAt)}.',
                                          FactoryRateLimited() =>
                                            'Refresh to try again.',
                                          _ =>
                                            'Check the controller connection, then refresh.',
                                        }),
                                      ],
                                      if (lastRead case final time?)
                                        Text(
                                          'Last successful read: ${_localTime(time)}',
                                        ),
                                    ],
                                  ),
                                ),
                              ),
                            widget.content(value),
                            const SliverToBoxAdapter(
                              child: SizedBox(height: 32),
                            ),
                          ],
                        ),
                      ),
                    ),
                  ),
                ),
        ),
      ),
    );
  }
}

String _localTime(DateTime time) {
  final local = time.toLocal();
  final stamp = local.toIso8601String().split('.').first.replaceFirst('T', ' ');
  final minutes = local.timeZoneOffset.inMinutes;
  String pad(int n) => n.toString().padLeft(2, '0');
  return '$stamp UTC${minutes < 0 ? '-' : '+'}'
      '${pad(minutes.abs() ~/ 60)}:${pad(minutes.abs() % 60)}';
}

class _Inset extends StatelessWidget {
  const _Inset({required this.child});
  final Widget child;

  @override
  Widget build(BuildContext context) => Padding(
    padding: const EdgeInsets.symmetric(horizontal: 20, vertical: 8),
    child: child,
  );
}

class _TeamHeading extends StatelessWidget {
  const _TeamHeading(this.team);
  final TeamPreset team;

  @override
  Widget build(BuildContext context) => _Inset(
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

class _SupervisorDetails extends StatelessWidget {
  const _SupervisorDetails({required this.observation});
  final SupervisorObservation? observation;

  @override
  Widget build(BuildContext context) {
    final o = observation;
    if (o == null) {
      return const _Inset(child: Text('No Supervisor observation reported'));
    }
    final status = switch (o.status) {
      'none' => 'No Supervisor bound',
      'healthy' => 'Check-in: Healthy',
      'late' => 'Check-in: Late',
      'absent' when o.checkedAt == null => 'No check-in recorded',
      'absent' when o.nextCheckAt == null => 'No next check-in reported',
      'absent' => 'Missed check-in',
      _ => 'Unknown Supervisor state',
    };
    final theme = Theme.of(context);
    final roles = BlueHourRoles.of(context);
    final (fill, ink) = switch (o.status) {
      'healthy' => (roles.success, roles.onSuccess),
      'late' || 'absent' => (roles.warning, roles.onWarning),
      _ => (
        theme.colorScheme.surfaceContainerHighest,
        theme.colorScheme.onSurfaceVariant,
      ),
    };
    return _Inset(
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
                Badge(
                  backgroundColor: fill,
                  textColor: ink,
                  textStyle: theme.textTheme.titleMedium,
                  padding: const EdgeInsets.symmetric(
                    horizontal: 8,
                    vertical: 2,
                  ),
                  label: Text(status),
                ),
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
            _Field('Last check-in', _reportedTime(o.checkedAt)),
            _Field('Next check due', _reportedTime(o.nextCheckAt)),
          ],
          if (o.status != 'none')
            _Field('Last report', _reportedText(o.note, 'No report provided')),
        ],
      ),
    );
  }

  static String _reportedTime(DateTime? t) =>
      t == null ? 'Not reported' : _localTime(t);

  static String _reportedText(String? value, String missing) =>
      value == null || value.trim().isEmpty ? missing : value;
}

class _Field extends StatelessWidget {
  const _Field(this.label, this.value, {this.detail});
  final String label, value;
  final String? detail;

  @override
  Widget build(BuildContext context) => MergeSemantics(
    child: Column(
      crossAxisAlignment: CrossAxisAlignment.start,
      children: [
        const Divider(),
        Text(label, style: Theme.of(context).textTheme.labelLarge),
        Text(value, style: Theme.of(context).textTheme.bodyLarge),
        if (detail case final text?) Text(text),
      ],
    ),
  );
}
