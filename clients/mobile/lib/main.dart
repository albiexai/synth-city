import 'dart:async';

import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'brand.dart';
import 'campaigns_screen.dart';
import 'controller_picker.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'overview_controller.dart';
import 'overview_dashboard.dart';
import 'recent_controllers.dart';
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

class _SynthMobileState extends State<SynthMobile> {
  late final OverviewController controller;
  late final FactoryClient client;
  final navigator = GlobalKey<NavigatorState>();
  late Uri origin;
  bool restored = false;
  bool denied = false;
  final recents = RecentControllers();
  Uri? pendingShortcut;
  bool savedWithoutName = false;

  @override
  void initState() {
    super.initState();
    client = widget.client ?? FactoryClient();
    unawaited(_restoreController());
  }

  Future<void> _restoreController() async {
    // VisibleRefresh starts on the shell's first frame. Resolve the saved
    // origin before mounting it so loopback never gets a speculative read.
    await recents.load();
    if (!mounted) return;
    origin =
        recents.entries.firstOrNull?.origin ??
        Uri.parse('http://127.0.0.1:18765');
    controller = OverviewController(client, origin, clock: client.now)
      ..addListener(_sessionChanged);
    setState(() => restored = true);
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
        onForget: (forgotten) {
          if (pendingShortcut == forgotten) pendingShortcut = null;
        },
      ),
    );
    if (!mounted || next == null) return;
    pendingShortcut = next;
    savedWithoutName = false;
    if (next != controller.origin) {
      controller.selectOrigin(next);
    } else {
      _rememberSuccessfulSelection();
    }
  }

  // Identity and Overview arrive independently. A public name alone is not a
  // successful connection; a late name may only label this explicit selection.
  void _rememberSuccessfulSelection() {
    if (pendingShortcut != controller.origin ||
        controller.status != OverviewStatus.current)
      return;
    final name = controller.factoryName;
    if (name == null && savedWithoutName) return;
    if (name == null) {
      savedWithoutName = true;
    } else {
      pendingShortcut = null;
    }
    unawaited(recents.remember(controller.origin, name));
  }

  void _sessionChanged() {
    final nextDenied = controller.status == OverviewStatus.signInRequired;
    if (nextDenied && !denied) {
      pendingShortcut = null;
      unawaited(recents.forget(controller.origin));
    } else {
      _rememberSuccessfulSelection();
    }
    if (origin == controller.origin && denied == nextDenied) return;
    // Close global overlays as well as discarding every tab's saved routes.
    navigator.currentState?.popUntil((route) => route.isFirst);
    setState(() {
      origin = controller.origin;
      denied = nextDenied;
    });
  }

  @override
  void dispose() {
    if (restored) {
      controller.dispose(); // Owns the client once initialized.
    } else {
      client.close();
    }
    recents.dispose();
    super.dispose();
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
    home: restored
        ? _Shell(
            key: ValueKey((origin, denied)),
            controller: controller,
            client: client,
            changeController: changeController,
          )
        : const Scaffold(body: Center(child: SquareMark(size: 96))),
  );
}
