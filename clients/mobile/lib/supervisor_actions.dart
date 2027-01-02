import 'dart:async';

import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'supervisor_card.dart';
import 'supervisor_launch.dart';
import 'supervisor_launch_words.dart';

/// Stop and restart of the owner's Supervisor. Each asks once.
class SupervisorActions extends StatefulWidget {
  const SupervisorActions({
    super.key,
    required this.session,
    required this.client,
    required this.origin,
    required this.onChanged,
    required this.onSignInRequired,
  });
  final SupervisorSession session;
  final FactoryClient client;
  final Uri origin;

  /// Reads the page again. Null while the page is stale: nothing is offered.
  final VoidCallback? onChanged;
  final VoidCallback onSignInRequired;

  @override
  State<SupervisorActions> createState() => _SupervisorActionsState();
}

class _SupervisorActionsState extends State<SupervisorActions> {
  static const _stillStopping =
      'Your Supervisor is still stopping. Refresh to see when it stopped.';
  static const _ended = {
    SupervisorState.stopped,
    SupervisorState.lost,
    SupervisorState.failed,
  };

  bool _busy = false;
  bool _refused = false; // This sign-in cannot control.
  String? _message;

  /// The session and state of the first new read after the result. After a
  /// refusal that opens the form, those from before the request: a launch in
  /// the form can give the first read a new session.
  (int, SupervisorState)? _seen;

  @override
  void didUpdateWidget(SupervisorActions oldWidget) {
    super.didUpdateWidget(oldWidget);
    final session = widget.session;
    // A rebuild gives the same object. Only a read gives a new one.
    if (_message == null || identical(session, oldWidget.session)) return;
    final read = (session.id, session.state);
    // "Still stopping" is old as soon as a read shows an end.
    if (_message == _stillStopping && _ended.contains(session.state) ||
        (_seen ??= read) != read) {
      _message = null;
    }
  }

  /// Asks once. With [warning], the answers wait until that read ends, so that
  /// a person sees the warning before an answer. Cancel works all the time.
  Future<T?> _ask<T>(
    String title,
    Map<String, T> answers, {
    Future<String?>? warning,
  }) => showDialog<T>(
    context: context,
    builder: (context) => FutureBuilder<String?>(
      future: warning,
      builder: (context, read) {
        final waits =
            warning != null && read.connectionState != ConnectionState.done;
        return AlertDialog(
          scrollable: true,
          title: Text(title),
          content: waits
              ? const Text('Reading the host warning…')
              : read.data == null
              ? null
              : HostWarning(read.data!),
          actions: [
            TextButton(
              onPressed: () => Navigator.pop(context),
              child: const Text('Cancel'),
            ),
            if (!waits)
              for (final MapEntry(:key, :value) in answers.entries)
                TextButton(
                  onPressed: () => Navigator.pop(context, value),
                  child: Text(key),
                ),
          ],
        );
      },
    ),
  );

  /// The host warning for a restart. A read that fails, is refused or takes
  /// more than 3 seconds gives none: the person can still restart.
  Future<String?> _hostWarning(SupervisorSession session) async {
    final provider = session.provider;
    if (provider == null) return null;
    try {
      final options = await widget.client
          .launchOptions(widget.origin, session.presetId, provider)
          .timeout(const Duration(seconds: 3));
      return options.hostWarning;
    } on TimeoutException {
      return null;
    } on FactoryReadException {
      return null;
    }
  }

  Future<void> _stop() async {
    final session = widget.session;
    final yes = await _ask('Stop your Supervisor?', {'Stop': true});
    if (yes == null) return;
    await _run(
      session,
      () => widget.client.stopSupervisor(widget.origin, session),
      'Your Supervisor stopped.',
    );
  }

  Future<void> _restart() async {
    final session = widget.session;
    final stopped = session.state == SupervisorState.stopped;
    final resume = await _ask(
      stopped ? 'Start your Supervisor again?' : 'Restart your Supervisor?',
      {
        if (session.canResume) 'Resume the last conversation': true,
        'Start fresh': false,
      },
      warning: _hostWarning(session),
    );
    if (resume == null) return;
    await _run(
      session,
      () => widget.client.restartSupervisor(
        widget.origin,
        session,
        resume: resume,
      ),
      stopped ? 'Your Supervisor started again.' : 'Your Supervisor restarted.',
    );
  }

  Future<void> _run(
    SupervisorSession session,
    Future<SupervisorChange> Function() post,
    String done,
  ) async {
    if (!mounted) return;
    setState(() {
      _busy = true;
      _refused = false;
      _message = null;
    });
    String? message;
    var refused = false;
    String? solve; // A refusal that another launch can solve.
    final before = (widget.session.id, widget.session.state);
    try {
      final change = await post();
      if (change case SupervisorRefused(
        :final code,
      ) when launchSolves.containsKey(code)) {
        solve = code;
      }
      message = switch (change) {
        SupervisorChanged(state: SupervisorState.stopping) => _stillStopping,
        SupervisorChanged() => done,
        SupervisorRefused(:final code) => _why(code),
        SupervisorUnconfirmed(found: null) =>
          'No clear answer came. Refresh to see what happened.',
        SupervisorUnconfirmed(:final found?) =>
          'No clear answer came. The list shows '
              '${found.id == session.id ? 'the same' : 'a new'} session: '
              '${found.state.name}.',
      };
    } on SignInRequired {
      widget.onSignInRequired();
    } on ReadForbidden catch (error) {
      refused = error.code == 'supervisor_control_required';
      message = _why(error.code);
    } on FactoryRateLimited {
      message = 'The controller asks you to wait. Nothing was changed.';
    } on FactoryReadException {
      message = 'The request was not sent. Check the connection.';
    }
    if (!mounted) return;
    setState(() {
      _busy = false;
      _refused = refused;
      _message = message;
      _seen = solve == null ? null : before;
    });
    final changed = widget.onChanged;
    if (solve != null) {
      await openSupervisorLaunch(
        context,
        client: widget.client,
        origin: widget.origin,
        onSignInRequired: widget.onSignInRequired,
        from: session,
        refusal: solve,
      );
    }
    changed?.call();
  }

  /// App text for the controller's code. Its own text is never shown.
  static String _why(String? code) => switch (code) {
    'supervisor_end_unproven' =>
      'The old Supervisor may still run. The controller could not confirm '
          'that its process ended. Nothing was started. Wait a minute, then '
          'try again.',
    'supervisor_stop_pending' =>
      'The Supervisor is still stopping. Wait a minute, then try again.',
    'supervisor_resume_unverified' =>
      'The last conversation cannot be resumed. Choose Start fresh.',
    'supervisor_launch_context_changed' =>
      'Your teams changed. The Supervisor was not restarted. Refresh the page.',
    'supervisor_control_required' =>
      'This sign-in cannot control the Supervisor.',
    null => 'The controller refused the request.',
    _ => launchSolves[code] ?? 'The controller refused the request · $code',
  };

  @override
  Widget build(BuildContext context) {
    final enabled = !_busy && widget.onChanged != null;
    final control = context.getInheritedWidgetOfExactType<PhoneControl>();
    return Column(
      crossAxisAlignment: CrossAxisAlignment.stretch,
      children: [
        if (widget.session.state == SupervisorState.running)
          TextButton.icon(
            onPressed: enabled ? _stop : null,
            icon: const Icon(Icons.stop_circle_outlined),
            label: const Text('Stop Supervisor'),
          ),
        if (widget.session.canRestart)
          TextButton.icon(
            onPressed: enabled ? _restart : null,
            icon: const Icon(Icons.restart_alt),
            label: Text(
              widget.session.state == SupervisorState.stopped
                  ? 'Start again'
                  : 'Restart Supervisor',
            ),
          ),
        if (_busy) const Text('Asking the controller…'),
        if (_message case final message?)
          Semantics(liveRegion: true, child: Text(message)),
        if (_refused)
          TextButton.icon(
            onPressed: control?.signInAgain,
            icon: const Icon(Icons.login),
            label: const Text('Sign in again to control it'),
          ),
      ],
    );
  }
}
