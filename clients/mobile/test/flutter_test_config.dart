import 'dart:async';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';

Future<void> testExecutable(FutureOr<void> Function() testMain) async {
  // Widget tests have no Android filesystem channel. Start each test with a
  // fresh installation; history-specific tests override this handler.
  const channel = MethodChannel('synth_mobile/recent_controllers');
  setUp(() {
    final messenger =
        TestWidgetsFlutterBinding.ensureInitialized().defaultBinaryMessenger;
    String? history;
    messenger.setMockMethodCallHandler(channel, (call) async {
      switch (call.method) {
        case 'read':
          return history;
        case 'write':
          history = call.arguments as String;
          return null;
        default:
          throw MissingPluginException();
      }
    });
    addTearDown(() => messenger.setMockMethodCallHandler(channel, null));
  });
  await testMain();
}
