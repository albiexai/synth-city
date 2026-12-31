import 'dart:async';
import 'dart:convert';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'brand.dart';
import 'factory_client.dart';
import 'read_components.dart';
import 'visible_refresh.dart';

final class FactoryIdentityMismatch implements Exception {
  const FactoryIdentityMismatch();
}

const _github = MethodChannel('synth_mobile/github');
const _devicePage = 'https://github.com/login/device';
const _expired = 'The code expired. Sign in again for a new code.';
const _failed = 'Could not complete sign-in. Please try again.';

Object? _json(FactoryResponse response) =>
    jsonDecode(utf8.decode(response.body));

// Only the short user code belongs on screen. Neither the opaque handle nor
// verification_uri is display text, and neither goes to the browser.
final class _Challenge {
  _Challenge(
    this.code,
    this.handle,
    this.interval,
    this.expiresAt,
    DateTime now,
  ) : nextPoll = now.add(interval);

  static final _code = RegExp(r'^[A-Za-z0-9]{4}-?[A-Za-z0-9]{4}$');
  static const _maxSeconds = 0x7fffffff;

  factory _Challenge.decode(FactoryResponse response, DateTime now) {
    if (response.statusCode != 200) throw const FactoryReadException();
    if (_json(response)
        case {
          'user_code': final String code,
          'handle': final String handle,
          'interval': final int seconds,
          'expires_in': final int lifetime,
        }
        when _code.hasMatch(code) &&
            handle.trim().isNotEmpty &&
            seconds > 0 &&
            seconds <= _maxSeconds &&
            lifetime > 0 &&
            lifetime <= _maxSeconds) {
      return _Challenge(
        code,
        handle,
        Duration(seconds: seconds),
        now.add(Duration(seconds: lifetime)),
        now,
      );
    }
    throw const FactoryReadException();
  }

  final String code, handle;
  final DateTime expiresAt;
  Duration interval;
  DateTime? nextPoll; // null while the controller owns the outstanding poll

  void _slowDown([Object? seconds]) {
    interval =
        seconds is int && seconds > interval.inSeconds && seconds <= _maxSeconds
        ? Duration(seconds: seconds)
        : interval + const Duration(seconds: 5);
  }

  void defer(FactoryResponse? response, DateTime now) {
    var pause = Duration.zero;
    if (response != null && response.statusCode == 429) {
      final limited = response.detailCode == 'too_many_signin_attempts';
      if (!limited) _slowDown();
      if (limited || response.retryAfter != null)
        pause = response.retryDelay(now);
    } else if (response != null &&
        response.statusCode == 202 &&
        response.body.isNotEmpty) {
      // 202 alone means pending, even when the response body was lost.
      try {
        final progress = _json(response);
        if (progress is Map<String, Object?> &&
            progress['status'] == 'slow_down') {
          _slowDown(progress['interval_seconds']);
        }
      } on FormatException {
        // Keep the last known interval.
      }
    }
    nextPoll = now.add(pause > interval ? pause : interval);
  }
}

class DeviceSignIn extends StatefulWidget {
  const DeviceSignIn({
    super.key,
    required this.client,
    required this.origin,
    required this.onSession,
    required this.changeController,
    this.again = false,
  });

  final FactoryClient client;
  final Uri origin;
  final Future<void> Function(PhoneSession) onSession;
  final VoidCallback changeController;

  /// The phone has a session for this factory and asks for a new one.
  /// [changeController] then goes back to it.
  final bool again;

  @override
  State<DeviceSignIn> createState() => _DeviceSignInState();
}

class _DeviceSignInState extends State<DeviceSignIn>
    with WidgetsBindingObserver {
  Timer? _timer;
  Object? _starting;
  _Challenge? _challenge;
  PhoneSession? _approved;
  bool _confirming = false;
  bool? _copied; // null until the person copies the code
  String? _problem;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didUpdateWidget(DeviceSignIn oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.origin != oldWidget.origin ||
        widget.client != oldWidget.client) {
      _reset();
    }
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    // Subscribe to changes in the covering route, including the picker dialog.
    ModalRoute.isCurrentOf(context);
    _schedule();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) => _schedule();

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _reset();
    super.dispose();
  }

  void _reset([String? problem]) {
    _timer?.cancel();
    _starting = null;
    _challenge = null;
    _approved = null;
    _confirming = false;
    _copied = null;
    _problem = problem;
  }

  void _stop([String? problem]) => setState(() => _reset(problem));

  Future<void> _start({required bool control}) async {
    if (_starting != null ||
        _challenge != null ||
        _confirming ||
        !VisibleRefresh.isVisible(context))
      return;
    final request = Object();
    setState(() {
      _starting = request;
      _problem = null;
    });
    try {
      final response = await widget.client.postAuth(
        widget.origin,
        AuthPost.start,
        // A factory older than 4.7 ignores the second field.
        body: {'client': 'mobile', if (control) 'supervisor_control': true},
      );
      if (_starting != request) return;
      final challenge = _Challenge.decode(response, widget.client.now());
      setState(() {
        _starting = null;
        _challenge = challenge;
      });
      _schedule();
    } on Exception catch (error) {
      if (_starting != request) return;
      _stop(switch (error) {
        FactoryRateLimited() => 'Too many sign-in attempts. Try again later.',
        ReadForbidden() => 'Not allowed',
        _ => _failed,
      });
    }
  }

  // One deadline, never periodic ticks. A covered route keeps its deadline
  // and a completed approval, but neither polls nor starts an identity read.
  void _schedule() {
    _timer?.cancel();
    final challenge = _challenge;
    if (challenge == null || !VisibleRefresh.isVisible(context)) return;
    final next = challenge.nextPoll;
    final deadline = next != null && next.isBefore(challenge.expiresAt)
        ? next
        : challenge.expiresAt;
    final delay = _approved != null
        ? Duration.zero
        : deadline.difference(widget.client.now());
    _timer = Timer(delay, () {
      if (!VisibleRefresh.isVisible(context)) return;
      if (_approved case final session?) {
        unawaited(_confirm(session));
      } else if (!widget.client.now().isBefore(challenge.expiresAt)) {
        _stop(_expired);
      } else if (challenge.nextPoll != null) {
        unawaited(_poll(challenge));
      }
    });
  }

  Future<void> _poll(_Challenge challenge) async {
    challenge.nextPoll = null;
    _schedule();
    FactoryResponse? response;
    try {
      response = await widget.client.postAuth(
        widget.origin,
        AuthPost.poll,
        body: {'handle': challenge.handle},
      );
    } on FactoryReadException {
      // No response: the controller can still accept this code on the next poll.
    }
    if (_challenge != challenge) return;
    final now = widget.client.now();
    if (!now.isBefore(challenge.expiresAt)) {
      _stop(_expired);
      return;
    }
    switch (response) {
      case FactoryResponse(statusCode: 200):
        try {
          if (_json(response) case {'session_token': final String token}) {
            final session = PhoneSession(widget.origin, token);
            if (VisibleRefresh.isVisible(context)) return _confirm(session);
            _approved = session;
            _schedule();
          } else {
            _stop(_failed);
          }
        } on FormatException {
          _stop(_failed);
        } on FactoryReadException {
          _stop(_failed);
        }
      case FactoryResponse(statusCode: 410):
      case FactoryResponse(statusCode: 400, detailCode: 'github_state_invalid'):
        _stop(_expired);
      case FactoryResponse(statusCode: 403):
        _stop(
          response.detailCode == 'access_denied'
              ? 'Sign-in was denied on GitHub.'
              : 'Not allowed',
        );
      default:
        challenge.defer(response, now);
        _schedule();
    }
  }

  Future<void> _confirm(PhoneSession session) async {
    setState(() {
      _reset();
      _confirming = true;
    });
    try {
      await widget.onSession(session);
    } on Exception catch (error) {
      if (!mounted || !_confirming) return;
      _stop(switch (error) {
        FactoryIdentityMismatch() =>
          'This is not the factory the code described',
        SignInRequired() => 'Your sign-in expired. Sign in again.',
        ReadForbidden() => 'Not allowed',
        _ => _failed,
      });
    }
  }

  // The only clipboard writer of this screen: the platform marks the clip as
  // sensitive. It takes the user code and never the handle or a token.
  Future<void> _copy(_Challenge challenge) async {
    var copied = false;
    try {
      copied =
          await _github.invokeMethod<bool>('copyCode', challenge.code) == true;
    } on PlatformException {
      // The code stays on screen for the person to type.
    } on MissingPluginException {
      // No registered clipboard writer.
    }
    if (_challenge == challenge) setState(() => _copied = copied);
  }

  Future<void> _copyAndOpen(_Challenge challenge) async {
    // Copy first: Android refuses a clipboard write behind the browser.
    await _copy(challenge);
    if (_challenge == challenge) await _open(challenge);
  }

  Future<void> _open(_Challenge challenge) async {
    try {
      if (await _github.invokeMethod<bool>('openExternal', _devicePage) == true)
        return;
    } on PlatformException {
      // Keep the address and code available for entry on another device.
    } on MissingPluginException {
      // No registered browser launcher.
    }
    if (_challenge == challenge) {
      setState(
        () =>
            _problem = 'Could not open GitHub. Enter the address in a browser.',
      );
    }
  }

  // A long press selects the code. Every way to copy the selection goes to
  // [_copy], and the menu offers no other action.
  Widget _code(_Challenge challenge, ThemeData theme) => Actions(
    actions: {
      CopySelectionTextIntent: CallbackAction<CopySelectionTextIntent>(
        onInvoke: (_) => _copy(challenge),
      ),
    },
    child: SelectionArea(
      contextMenuBuilder: (context, region) =>
          AdaptiveTextSelectionToolbar.buttonItems(
            anchors: region.contextMenuAnchors,
            buttonItems: [
              ContextMenuButtonItem(
                type: ContextMenuButtonType.copy,
                onPressed: () {
                  region.hideToolbar();
                  unawaited(_copy(challenge));
                },
              ),
            ],
          ),
      child: Text(
        challenge.code,
        key: const ValueKey('device-user-code'),
        textDirection: TextDirection.ltr,
        style: theme.textTheme.headlineMedium!.copyWith(
          fontFamily: 'monospace',
        ),
      ),
    ),
  );

  @override
  Widget build(BuildContext context) {
    final theme = Theme.of(context);
    final challenge = _challenge;
    final active = _starting != null || challenge != null;
    final title = _confirming
        ? 'Checking factory'
        : challenge != null
        ? 'Waiting for approval'
        : widget.again
        ? 'Sign in again'
        : 'Sign in needed';
    return PopScope(
      canPop: !active,
      onPopInvokedWithResult: (popped, _) {
        if (!popped && active) _stop();
      },
      child: Scaffold(
        body: SafeArea(
          child: Align(
            alignment: Alignment.topCenter,
            child: ConstrainedBox(
              constraints: const BoxConstraints(maxWidth: 640),
              child: SingleChildScrollView(
                padding: const EdgeInsets.fromLTRB(20, 16, 20, 24),
                child: Column(
                  crossAxisAlignment: CrossAxisAlignment.stretch,
                  children: [
                    Row(
                      children: [
                        const SquareMark(),
                        const SizedBox(width: 10),
                        Expanded(
                          child: FactoryIdentity(
                            origin: widget.origin,
                            name: null,
                          ),
                        ),
                      ],
                    ),
                    const SizedBox(height: 24),
                    ReadCard(
                      child: Column(
                        crossAxisAlignment: CrossAxisAlignment.stretch,
                        children: [
                          Semantics(
                            header: true,
                            liveRegion: true,
                            child: Text(
                              title,
                              style: theme.textTheme.titleLarge,
                            ),
                          ),
                          const SizedBox(height: 8),
                          if (challenge != null) ...[
                            const Text(
                              'Enter this code on GitHub, then return here.',
                            ),
                            const SizedBox(height: 16),
                            Wrap(
                              spacing: 16,
                              runSpacing: 8,
                              crossAxisAlignment: WrapCrossAlignment.center,
                              children: [
                                _code(challenge, theme),
                                OutlinedButton(
                                  style: OutlinedButton.styleFrom(
                                    minimumSize: const Size(48, 48),
                                  ),
                                  onPressed: () => _copy(challenge),
                                  child: const Text('Copy code'),
                                ),
                              ],
                            ),
                            if (_copied case final copied?) ...[
                              const SizedBox(height: 8),
                              Semantics(
                                liveRegion: true,
                                child: Text(
                                  copied
                                      ? 'Code copied.'
                                      : 'Could not copy the code. Type it on GitHub.',
                                  style: theme.textTheme.bodyMedium!.copyWith(
                                    color: copied
                                        ? theme.colorScheme.onSurfaceVariant
                                        : theme.colorScheme.error,
                                  ),
                                ),
                              ),
                            ],
                            const SizedBox(height: 8),
                            Text(
                              _devicePage,
                              textDirection: TextDirection.ltr,
                              style: theme.textTheme.bodyMedium!.copyWith(
                                color: theme.colorScheme.onSurfaceVariant,
                              ),
                            ),
                          ] else
                            Text(
                              _confirming
                                  ? 'Confirming the factory’s identity…'
                                  : _starting != null
                                  ? 'Requesting a GitHub code…'
                                  : 'Check the address above. Then sign in with GitHub.',
                            ),
                          if (!active && !_confirming) ...[
                            const SizedBox(height: 12),
                            const Text(
                              'This app can type to your Supervisor, start it and stop it. '
                              'Starting it can change which Supervisor a team has. '
                              'Everything else stays read-only.',
                            ),
                          ],
                          if (_problem case final message?) ...[
                            const SizedBox(height: 12),
                            Semantics(
                              liveRegion: true,
                              child: Text(
                                message,
                                style: theme.textTheme.bodyMedium!.copyWith(
                                  color: theme.colorScheme.error,
                                ),
                              ),
                            ),
                          ],
                          if (!_confirming && _starting == null) ...[
                            const SizedBox(height: 16),
                            FilledButton(
                              style: FilledButton.styleFrom(
                                minimumSize: const Size(48, 48),
                                // The longer label wraps at large text.
                                padding: challenge == null
                                    ? null
                                    : const EdgeInsets.symmetric(
                                        horizontal: 16,
                                        vertical: 8,
                                      ),
                              ),
                              onPressed: challenge == null
                                  ? () => _start(control: true)
                                  : () => _copyAndOpen(challenge),
                              child: Text(
                                challenge == null
                                    ? 'Allow control'
                                    : 'Copy code and open GitHub',
                                textAlign: challenge == null
                                    ? null
                                    : TextAlign.center,
                              ),
                            ),
                            if (challenge == null) ...[
                              const SizedBox(height: 8),
                              OutlinedButton(
                                style: OutlinedButton.styleFrom(
                                  minimumSize: const Size(48, 48),
                                ),
                                onPressed: () => _start(control: false),
                                child: const Text('Read only'),
                              ),
                            ],
                          ],
                          if (active) ...[
                            const SizedBox(height: 8),
                            TextButton(
                              onPressed: () => _stop(),
                              child: const Text('Cancel'),
                            ),
                          ],
                        ],
                      ),
                    ),
                    const SizedBox(height: 8),
                    TextButton(
                      onPressed: _confirming ? null : widget.changeController,
                      child: Text(widget.again ? 'Back' : 'Factories'),
                    ),
                  ],
                ),
              ),
            ),
          ),
        ),
      ),
    );
  }
}
