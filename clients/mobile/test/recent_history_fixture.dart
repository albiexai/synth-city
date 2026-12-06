import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';

/// An empty installation for widget tests that launch SynthMobile.
void mockRecentControllerHistory() {
  const channel = MethodChannel('synth_mobile/recent_controllers');
  final messenger =
      TestDefaultBinaryMessengerBinding.instance.defaultBinaryMessenger;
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
}
