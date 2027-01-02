import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'navigation_controls.dart';
import 'supervisor_card.dart';
import 'supervisor_launch_words.dart';

const _unreadable = 'The factory could not be read. Open the form again.';
const _otherSupervisor =
    'This team has another Supervisor. Choose a team that has none of its own.';

/// Opens the form for [teamId], or filled in from the refused session [from].
Future<void> openSupervisorLaunch(
  BuildContext context, {
  required FactoryClient client,
  required Uri origin,
  required VoidCallback onSignInRequired,
  int? teamId,
  SupervisorSession? from,
  String? refusal,
}) => Navigator.of(context).push<void>(
  mobileRoute(
    context,
    (_) => SupervisorLaunchForm(
      client: client,
      origin: origin,
      onSignInRequired: onSignInRequired,
      teamId: teamId,
      from: from,
      refusal: refusal,
    ),
  ),
);

bool _ownAndActive(SupervisorSession session) =>
    session.role == SupervisorRole.type && supervisorIsActive(session.state);

/// The way into the form from a team, for a phone that may control.
class SupervisorLaunchButton extends StatelessWidget {
  const SupervisorLaunchButton({
    super.key,
    required this.client,
    required this.origin,
    required this.teamId,
    required this.session,
    required this.onChanged,
    required this.onSignInRequired,
  });
  final FactoryClient client;
  final Uri origin;
  final int teamId;
  final SupervisorSession? session;

  /// Reads the page again. Null while the page is stale: nothing is offered.
  final VoidCallback? onChanged;
  final VoidCallback onSignInRequired;

  @override
  Widget build(BuildContext context) {
    final control = context.dependOnInheritedWidgetOfExactType<PhoneControl>();
    final own = session;
    if (control?.allowed != true || own != null && _ownAndActive(own)) {
      return const SizedBox.shrink();
    }
    final changed = onChanged;
    return TextButton.icon(
      onPressed: changed == null
          ? null
          : () async {
              await openSupervisorLaunch(
                context,
                client: client,
                origin: origin,
                teamId: teamId,
                onSignInRequired: onSignInRequired,
              );
              changed();
            },
      icon: const Icon(Icons.play_arrow),
      label: const Text('Launch Supervisor'),
    );
  }
}

/// Launch your Supervisor: one team that you direct and one of its
/// repositories.
class SupervisorLaunchForm extends StatefulWidget {
  const SupervisorLaunchForm({
    super.key,
    required this.client,
    required this.origin,
    required this.onSignInRequired,
    this.teamId,
    this.from,
    this.refusal,
  });
  final FactoryClient client;
  final Uri origin;
  final VoidCallback onSignInRequired;
  final int? teamId;

  /// The session whose restart the controller refused, and why.
  final SupervisorSession? from;
  final String? refusal;

  @override
  State<SupervisorLaunchForm> createState() => _SupervisorLaunchFormState();
}

class _SupervisorLaunchFormState extends State<SupervisorLaunchForm> {
  List<TeamPreset>? _teams;
  var _sessions = <SupervisorSession>[];
  var _repositories = <TeamRepository>[];
  SupervisorLaunchOptions? _options;
  String? _now; // Which Supervisor the team has.
  int? _team, _scope;
  var _provider = 'claude-code';
  // Empty: the team default. Null: the owner must choose.
  String? _model = '', _effort = '', _mode;
  SupervisorMark? _pending; // A launch that no answer confirmed.
  String? _message;
  bool _busy = false, _done = false, _refused = false;
  bool _oldActive = false; // Your Supervisor of this team still runs.
  bool _taken = false; // The team has another Supervisor.

  @override
  void initState() {
    super.initState();
    _load();
  }

  Future<void> _try(Future<void> Function() work, String failed) async {
    try {
      await work();
    } on SignInRequired {
      widget.onSignInRequired();
    } on ReadForbidden catch (error) {
      _set(() {
        _refused = error.code == 'supervisor_control_required';
        _message = launchRefusalText(error.code);
      });
    } on FactoryRateLimited {
      _set(() => _message = 'The controller asks you to wait.');
    } on FactoryReadException {
      _set(() => _message = failed);
    }
  }

  void _set(VoidCallback change) {
    if (mounted) setState(change);
  }

  Future<void> _read(Future<void> Function() read) => _try(read, _unreadable);

  Future<void> _load() => _read(() async {
    final client = widget.client;
    final directed = await client.directedTeams(widget.origin);
    final teams = [
      for (final team in await client.teams(widget.origin))
        if (directed.contains(team.id)) team,
    ];
    _sessions = await client.supervisorSessions(widget.origin);
    if (!mounted) return;
    setState(() => _teams = teams);
    // A team that was asked for is never replaced by another one.
    final wanted = widget.from?.presetId ?? widget.teamId;
    final team = wanted == null
        ? teams.firstOrNull?.id
        : teams.any((t) => t.id == wanted)
        ? wanted
        : null;
    if (team != null) await _chooseTeam(team);
  });

  /// The session with the defaults: the refused one, or the last own one.
  SupervisorSession? _source(int team) => widget.from?.presetId == team
      ? widget.from
      : _sessions
            .where((s) => s.presetId == team && s.role == SupervisorRole.type)
            .firstOrNull;

  Future<void> _chooseTeam(int team) async {
    final source = _source(team);
    setState(() {
      _team = team;
      _scope = null;
      _repositories = [];
      _options = null;
      _now = null;
      _mode = null;
      _taken = false;
      _oldActive = _sessions.any((s) => s.presetId == team && _ownAndActive(s));
      if (!_done) _message = null;
      _provider = harnessNames.containsKey(source?.provider)
          ? source!.provider!
          : 'claude-code';
    });
    await _read(() async {
      final repositories = await widget.client.teamRepositories(
        widget.origin,
        team,
      );
      final summary = await widget.client.teamSummary(widget.origin, team);
      if (!mounted || team != _team) return;
      setState(() {
        _repositories = repositories;
        _scope = repositories.any((r) => r.id == source?.scopeId)
            ? source!.scopeId
            : repositories.firstOrNull?.id;
        final (now, taken) = _describe(summary);
        _now = now;
        _taken = taken;
      });
      await _loadOptions();
    });
  }

  /// What the phone knows about the team's Supervisor, and whether it is
  /// another one. A visible session says whose it is: yours, or one you watch.
  (String, bool) _describe(TeamSummary summary) {
    final actor = summary.supervisor?.actorId;
    final roles = {
      for (final session in _sessions)
        if (session.actorId == actor) session.role,
    };
    final source = summary.supervisorSource;
    if (roles.contains(SupervisorRole.type)) {
      return ('This team already uses your Supervisor.', false);
    }
    if (source == 'factory' || summary.supervisor?.status == 'none') {
      return ('After the launch, this team uses your Supervisor.', false);
    }
    if (source == 'team' && roles.contains(SupervisorRole.watch)) {
      return (_otherSupervisor, true);
    }
    return (
      "A launch may change this team's Supervisor. The factory does not "
          'replace one that is set directly for the team.',
      false,
    );
  }

  Future<void> _loadOptions() async {
    final team = _team!, provider = _provider;
    // The app knows a factory older than 4.7 from its sign-in.
    final control = context.getInheritedWidgetOfExactType<PhoneControl>();
    final older = control != null && control.allowed == null;
    setState(() => _options = null);
    await _try(
      () async {
        final options = await widget.client.launchOptions(
          widget.origin,
          team,
          provider,
        );
        if (!mounted || team != _team || provider != _provider) return;
        final source = _source(team);
        final same = source?.provider == provider ? source : null;
        final refusal = identical(source, widget.from) ? widget.refusal : null;
        final offered = options.permissionModes.where(
          permissionModeWords.containsKey,
        );
        final last = source?.permissionMode;
        setState(() {
          _options = options;
          // A refused value, or one that is not offered, is never chosen again
          // or replaced silently.
          _model = refusal == 'supervisor_model_incompatible'
              ? null
              : same?.model == null
              ? ''
              : options.models.contains(same!.model)
              ? same.model
              : null;
          _effort = options.efforts.contains(same?.effort) ? same!.effort! : '';
          _mode = offered.contains(_mode)
              ? _mode
              : refusal == 'supervisor_permission_mode_not_allowed'
              ? null
              : last == null
              ? offered.firstOrNull
              : offered.contains(last)
              ? last
              : null;
        });
      },
      older
          ? 'A launch from a phone needs a factory with version 4.7 or later.'
          : _unreadable,
    );
  }

  Future<void> _launch({bool confirmed = false}) async {
    if (_busy) return; // One launch for two taps.
    setState(() {
      _busy = true;
      _refused = false;
      _message = null;
    });
    var ask = false;
    await _try(() async {
      final result = await widget.client.launchSupervisor(
        widget.origin,
        (
          team: _team!,
          scope: _scope!,
          provider: _provider,
          model: _model!.isEmpty ? null : _model,
          effort: _effort!.isEmpty ? null : _effort,
          mode: _mode!,
        ),
        confirmExternalStopped: confirmed,
        pending: _pending,
        oldActor: widget.from?.presetId == _team ? widget.from?.actorId : null,
      );
      _set(() {
        switch (result) {
          case SupervisorStarted(:final state):
            _pending = null;
            _say(state);
          case SupervisorStartRefused(code: 'external_supervisor_recent')
              when !confirmed:
            ask = true;
          case SupervisorStartRefused(:final code, :final step):
            _taken = code == 'team_has_other_supervisor';
            _message = _taken
                ? '$_otherSupervisor Nothing was changed.'
                : launchRefusalText(code, step);
          case SupervisorLookedUp():
            _lookedUp(result);
          case SupervisorNotSent():
            _message = 'The session list could not be read. Nothing was sent.';
          case SupervisorOldActive():
            _oldActive = true;
        }
      });
    }, 'The request was not sent. Check the connection.');
    _set(() => _busy = false);
    if (ask && mounted && await _externalStopped()) {
      await _launch(confirmed: true);
    }
  }

  void _lookedUp(SupervisorLookedUp result) {
    // A shown match ends the lookup. Of several, none is chosen.
    _pending = result.mark;
    if (result.found case [final only]) {
      _pending = null;
      _say(only.state);
    } else {
      _message = launchLookupText(result.found);
    }
  }

  void _say(SupervisorState state) {
    _done = supervisorIsActive(state);
    _message = launchStateText(state);
  }

  Future<void> _checkAgain() async {
    if (_busy) return;
    setState(() => _busy = true);
    await _read(() async {
      final result = await widget.client.lookForLaunch(
        widget.origin,
        _pending!,
      );
      _set(() => _lookedUp(result));
    });
    _set(() => _busy = false);
  }

  Future<bool> _externalStopped() async =>
      await showDialog<bool>(
        context: context,
        builder: (context) => AlertDialog(
          scrollable: true,
          title: const Text('Another Supervisor checked in recently'),
          content: const Text(
            'Two Supervisors acting for the same teams would conflict. Stop '
            'the other one, then confirm that you stopped it.',
          ),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('Cancel'),
            ),
            TextButton(
              onPressed: () => Navigator.pop(context, true),
              child: const Text('I stopped it'),
            ),
          ],
        ),
      ) ??
      false;

  Widget _choice<T extends Object>(
    String label,
    T? value,
    Map<T, String> choices,
    ValueChanged<T?> onChosen,
  ) => Padding(
    padding: const EdgeInsets.only(bottom: 12),
    child: InputDecorator(
      decoration: InputDecoration(labelText: label),
      child: DropdownButtonHideUnderline(
        child: DropdownButton<T>(
          key: ValueKey('launch-$label'),
          value: choices.containsKey(value) ? value : null,
          hint: const Text('Choose'),
          isExpanded: true,
          itemHeight: null,
          items: [
            for (final MapEntry(:key, value: text) in choices.entries)
              DropdownMenuItem(value: key, child: Text(text)),
          ],
          onChanged: _busy ? null : onChosen,
        ),
      ),
    ),
  );

  @override
  Widget build(BuildContext context) {
    final teams = _teams;
    final options = _options;
    final ready =
        _scope != null &&
        options != null &&
        _model != null &&
        _mode != null &&
        !_busy &&
        !_done &&
        !_taken &&
        !_oldActive;
    final control = context.getInheritedWidgetOfExactType<PhoneControl>();
    return Scaffold(
      appBar: AppBar(title: const Text('Launch your Supervisor')),
      body: SingleChildScrollView(
        padding: const EdgeInsets.all(20),
        child: Column(
          crossAxisAlignment: CrossAxisAlignment.stretch,
          children: [
            if (launchSolves[widget.refusal] case final reason?) ...[
              Text('The restart was refused. $reason'),
              const SizedBox(height: 12),
            ],
            if (teams == null)
              Text(_message == null ? 'Reading your teams…' : '')
            else if (teams.isEmpty)
              const Text(
                'You are not a Director of any team, so there is nothing to '
                'launch.',
              )
            else ...[
              _choice('Team', _team, {
                for (final team in teams) team.id: team.name,
              }, (team) => _chooseTeam(team!)),
              if (_team == null)
                const Text(
                  'You are not a Director of that team. Choose a team that '
                  'you direct.',
                ),
            ],
            if (teams != null && _team != null) ...[
              if (_now case final now?) ...[
                Text(now),
                const SizedBox(height: 12),
              ],
              _choice('Repository', _scope, {
                for (final repo in _repositories) repo.id: repo.name,
              }, (scope) => setState(() => _scope = scope)),
              if (_now != null && _repositories.isEmpty)
                const Text('This team has no repository.'),
              _choice('Harness', _provider, harnessNames, (provider) {
                _provider = provider!;
                // The reason stays while it keeps Launch off.
                if (!_done && !_taken) _message = null;
                _loadOptions();
              }),
              if (options != null) ...[
                _choice('Model', _model, {
                  '': options.defaultModel == null
                      ? 'Harness default'
                      : 'Team default: ${options.defaultModel}',
                  for (final model in options.models) model: model,
                }, (model) => setState(() => _model = model)),
                _choice('Effort', _effort, {
                  '': options.defaultEffort == null
                      ? 'Harness default'
                      : 'Team default: ${options.defaultEffort}',
                  for (final effort in options.efforts) effort: effort,
                }, (effort) => setState(() => _effort = effort)),
                const Text('When it needs permission'),
                RadioGroup<String>(
                  groupValue: _mode,
                  onChanged: (mode) {
                    if (!_busy) setState(() => _mode = mode);
                  },
                  child: Column(
                    children: [
                      for (final id in options.permissionModes.where(
                        permissionModeWords.containsKey,
                      ))
                        RadioListTile<String>(
                          contentPadding: EdgeInsets.zero,
                          value: id,
                          title: Text(permissionModeWords[id]!.$1),
                          subtitle: Text(
                            permissionModeWords[id]!.$2[_provider]!,
                          ),
                        ),
                    ],
                  ),
                ),
                const Text(
                  'Full access is not offered on the phone. Use the web app.',
                ),
              ],
              const SizedBox(height: 16),
              if (_oldActive) const Text('Stop the current Supervisor first.'),
              if (options?.hostWarning case final warning?) ...[
                HostWarning(warning),
                const SizedBox(height: 8),
              ],
              FilledButton(
                onPressed: ready ? _launch : null,
                child: const Text('Launch'),
              ),
            ],
            if (_busy) const Text('Asking the controller…'),
            if (_message case final message?)
              Semantics(liveRegion: true, child: Text(message)),
            if (_pending != null)
              TextButton(
                onPressed: _busy ? null : _checkAgain,
                child: const Text('Check again'),
              ),
            if (_refused)
              TextButton.icon(
                onPressed: control?.signInAgain,
                icon: const Icon(Icons.login),
                label: const Text('Sign in again to control it'),
              ),
          ],
        ),
      ),
    );
  }
}
