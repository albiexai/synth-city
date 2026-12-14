import 'dart:async';

import 'package:flutter/material.dart';
import 'package:flutter/services.dart';

import 'blue_hour.dart';
import 'brand.dart';
import 'campaigns_screen.dart';
import 'controller_picker.dart';
import 'device_sign_in.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'overview_controller.dart';
import 'overview_dashboard.dart';
import 'recent_controllers.dart';
import 'session_store.dart';
import 'teams_screen.dart';
import 'visible_refresh.dart';
import 'work_screens.dart';

part 'navigation_shell.dart';

void main() => runApp(const SynthMobile());

class SynthMobile extends StatefulWidget {
  const SynthMobile({super.key, this.client});

  final FactoryClient? client;

  @override
  State<SynthMobile> createState() => _SynthMobileState();
}

enum _Access { checking, blocked, signIn, signedIn, anonymous }

class _SynthMobileState extends State<SynthMobile> {
  static const sessions = SessionStore();
  static final loopback = Uri.parse('http://127.0.0.1:18765');
  final recents = RecentControllers();
  final navigator = GlobalKey<NavigatorState>();
  late final FactoryClient client = widget.client ?? FactoryClient();
  late final controller = OverviewController(
    client,
    loopback,
    clock: client.now,
  )..addListener(_sessionChanged);
  Uri get origin => controller.origin;
  int selection = 0;
  _Access access = _Access.checking;
  String? problem;
  String? instanceId;
  bool rememberAnonymous = false;
  bool denied = false;
  bool phoneSignIn = false;

  @override
  void initState() {
    super.initState();
    unawaited(_restoreController());
  }

  Future<void> _restoreController() async {
    await recents.load();
    if (!mounted) return;
    await _select(recents.entries.firstOrNull?.origin ?? loopback);
  }

  Future<void> changeController(BuildContext context) async {
    final next = await showDialog<Uri>(
      context: context,
      animationStyle: MediaQuery.disableAnimationsOf(context)
          ? AnimationStyle.noAnimation
          : null,
      builder: (_) => ControllerPicker(
        current: origin,
        recents: recents,
        showNamesFor: (uri) =>
            uri == origin &&
            (access == _Access.signedIn ||
                access == _Access.anonymous && !denied),
        onForget: (forgotten) {
          if (forgotten != origin) return;
          rememberAnonymous = false;
          if (access == _Access.signedIn) {
            _reset(origin);
            _block('Choose a factory to continue.');
          }
        },
      ),
    );
    if (mounted && next != null) await _select(next, explicit: true);
  }

  // Invalidate all old route callbacks before awaiting any new identity read.
  void _reset(Uri next) {
    selection++;
    client.selectAccess((_) => throw const SignInRequired());
    access = _Access.checking;
    instanceId = null;
    problem = null;
    denied = false;
    rememberAnonymous = false;
    controller.selectOrigin(next, reconnect: true);
    setState(() {});
  }

  void _block(String message) => setState(() {
    problem = message;
    access = _Access.blocked;
  });

  Future<void> _select(
    Uri next, {
    bool explicit = false,
    bool checkSignIn = false,
  }) async {
    _reset(next);
    final current = selection;
    if (!FactoryClient.allowsRead(next)) {
      _block('Choose a factory to continue.');
      return;
    }
    try {
      final saved = await sessions.read(next);
      if (!mounted || current != selection) return;
      // Preserve the anonymous debug-loopback journey, without a speculative
      // status read or a fallback to it for any HTTPS factory.
      if (next.scheme == 'http' && saved == null && !checkSignIn) {
        client.selectAccess((uri) {
          if (uri != next) throw const SignInRequired();
          return null;
        });
        rememberAnonymous = explicit;
        setState(() => access = _Access.anonymous);
        return;
      }
      final status = await client.authStatus(next);
      if (!mounted || current != selection) return;
      if (status == null) {
        _block('This factory needs Synth City 4.5 or later.');
      } else if (!status.enabled) {
        _block(
          'This factory has sign-in off. The app connects only to factories with sign-in.',
        );
      } else {
        instanceId = status.instanceId;
        phoneSignIn = status.deviceFlow;
        if (saved != null) {
          try {
            await _confirm(saved, current, restore: true);
            return;
          } on SignInRequired {
            await sessions.delete(next);
            if (!mounted || current != selection) return;
          } on FactoryIdentityMismatch {
            await sessions.delete(next);
            if (mounted && current == selection) {
              _block('This is not the factory the code described');
            }
            return;
          }
        }
        if (!status.deviceFlow) {
          _block('Sign-in from a phone is not enabled');
        } else {
          setState(() => access = _Access.signIn);
        }
      }
    } on Exception catch (error) {
      if (!mounted || current != selection) return;
      _block(switch (error) {
        PlatformException() || MissingPluginException() =>
          'Unlock this phone to use secure session storage.',
        ReadForbidden() => 'Not allowed',
        FactoryRateLimited() => 'Rate limited. Try again later.',
        SignInRequired() => 'Sign in needed',
        FormatException() =>
          'This factory needs Synth City 4.6 or later for phone sign-in.',
        _ => 'Not reachable from this network',
      });
    }
  }

  Future<void> _confirm(
    PhoneSession candidate,
    int current, {
    bool restore = false,
  }) async {
    if (!mounted || current != selection || candidate.origin != origin) return;
    final identity = await client.authMe(candidate);
    if (!mounted || current != selection) return;
    if (identity.instanceId == null || identity.instanceId != instanceId) {
      throw FactoryIdentityMismatch();
    }
    // Never persist an unverified session, even if the app dies mid-check.
    if (!restore) await sessions.write(candidate);
    if (!mounted || current != selection) return;
    final name = identity.name ?? origin.host;
    denied = false;
    controller.selectOrigin(origin, reconnect: true, verifiedName: name);
    client.selectAccess((uri) {
      if (uri != candidate.origin) throw const SignInRequired();
      return candidate;
    }, onUnauthorized: controller.onSignInRequired);
    setState(() => access = _Access.signedIn);
    unawaited(recents.remember(origin, name));
  }

  Future<void> _expire() async {
    final current = selection;
    client.selectAccess((_) => throw const SignInRequired());
    setState(() => access = _Access.checking);
    try {
      await sessions.delete(origin);
      if (!mounted || current != selection) return;
      if (phoneSignIn) {
        setState(() => access = _Access.signIn);
      } else {
        _block('Sign-in from a phone is not enabled');
      }
    } on Exception {
      if (mounted && current == selection)
        _block('Could not clear this session. Unlock the phone and try again.');
    }
  }

  void _sessionChanged() {
    if (controller.status == OverviewStatus.signInRequired && !denied) {
      // Drop every observation and close any overlay, including a terminal.
      navigator.currentState?.popUntil((route) => route.isFirst);
      denied = true;
      if (access == _Access.signedIn) {
        unawaited(_expire());
      } else {
        setState(() => rememberAnonymous = false);
      }
    } else if (rememberAnonymous &&
        controller.status == OverviewStatus.current) {
      if (controller.factoryName != null) rememberAnonymous = false;
      unawaited(recents.remember(origin, controller.factoryName));
    }
  }

  @override
  void dispose() {
    controller.dispose();
    recents.dispose();
    super.dispose();
  }

  Widget _home(BuildContext context) {
    final current = selection;
    return switch (access) {
      _Access.checking => const Scaffold(
        body: Center(child: SquareMark(size: 96)),
      ),
      _Access.signIn => DeviceSignIn(
        key: ValueKey(current),
        client: client,
        origin: origin,
        onSession: (candidate) => _confirm(candidate, current),
        changeController: () => changeController(context),
      ),
      _Access.blocked => Scaffold(
        appBar: AppBar(title: const Text('Connect to a factory')),
        body: SafeArea(
          child: ListView(
            padding: const EdgeInsets.all(20),
            children: [
              if (FactoryClient.allowsRead(origin)) ...[
                Text(origin.origin, textDirection: TextDirection.ltr),
                const SizedBox(height: 16),
              ],
              Text(problem!, style: Theme.of(context).textTheme.titleLarge),
              const SizedBox(height: 24),
              FilledButton(
                onPressed: () => changeController(context),
                child: const Text('Change controller'),
              ),
              if (FactoryClient.allowsRead(origin))
                TextButton(
                  onPressed: () => _select(origin),
                  child: const Text('Retry'),
                ),
            ],
          ),
        ),
      ),
      _Access.signedIn || _Access.anonymous => _Shell(
        key: ValueKey((current, denied)),
        controller: controller,
        client: client,
        changeController: changeController,
        checkSignIn: () => _select(origin, checkSignIn: true),
      ),
    };
  }

  @override
  Widget build(BuildContext context) => MaterialApp(
    title: 'Synth City',
    navigatorKey: navigator,
    debugShowCheckedModeBanner: false,
    theme: blueHourTheme(Brightness.light),
    darkTheme: blueHourTheme(Brightness.dark),
    themeMode: ThemeMode.system,
    themeAnimationStyle: MediaQuery.disableAnimationsOf(context)
        ? AnimationStyle.noAnimation
        : null,
    builder: (context, child) => MediaQuery.disableAnimationsOf(context)
        ? Theme(
            data: Theme.of(
              context,
            ).copyWith(splashFactory: NoSplash.splashFactory),
            child: child!,
          )
        : child!,
    home: Builder(builder: _home),
  );
}
