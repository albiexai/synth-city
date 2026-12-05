import 'package:flutter/material.dart';

import 'blue_hour.dart';
import 'brand.dart';
import 'campaigns_screen.dart';
import 'factory_client.dart';
import 'navigation_controls.dart';
import 'overview_controller.dart';
import 'overview_dashboard.dart';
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
  bool denied = false;

  @override
  void initState() {
    super.initState();
    client = widget.client ?? FactoryClient();
    origin = Uri.parse('http://127.0.0.1:18765');
    controller = OverviewController(client, origin, clock: client.now)
      ..addListener(_sessionChanged);
  }

  void _sessionChanged() {
    final nextDenied = controller.status == OverviewStatus.signInRequired;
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
    controller.dispose();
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
    home: _Shell(
      key: ValueKey((origin, denied)),
      controller: controller,
      client: client,
    ),
  );
}

class _OriginDialog extends StatefulWidget {
  const _OriginDialog({required this.current});
  final Uri current;
  @override
  State<_OriginDialog> createState() => _OriginDialogState();
}

class _OriginDialogState extends State<_OriginDialog> {
  late final input = TextEditingController(text: widget.current.toString());
  String? error;

  @override
  void dispose() {
    input.dispose();
    super.dispose();
  }

  void submit() {
    try {
      final origin = FactoryClient.parseOrigin(input.text.trim());
      Navigator.pop(context, origin);
    } on FormatException {
      setState(
        () => error =
            'Enter a controller origin only, without credentials, path, query or fragment.',
      );
    }
  }

  @override
  Widget build(BuildContext context) => AlertDialog(
    scrollable: true,
    title: const Text('Change controller'),
    content: Column(
      mainAxisSize: MainAxisSize.min,
      children: [
        const Text(
          'Use a disposable controller. HTTP is for the debug emulator loopback only.',
        ),
        const SizedBox(height: 16),
        TextField(
          controller: input,
          keyboardType: TextInputType.url,
          autocorrect: false,
          enableSuggestions: false,
          onSubmitted: (_) => submit(),
          decoration: InputDecoration(
            labelText: 'Controller origin',
            errorText: error,
            errorMaxLines: 5,
          ),
        ),
      ],
    ),
    actions: [
      TextButton(
        onPressed: () => Navigator.pop(context),
        child: const Text('Cancel'),
      ),
      FilledButton(onPressed: submit, child: const Text('Connect')),
    ],
  );
}
