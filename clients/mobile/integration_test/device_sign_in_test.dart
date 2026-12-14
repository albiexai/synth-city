import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/main.dart' as app;
import 'package:synth_mobile/recent_controllers.dart';
import 'package:synth_mobile/session_store.dart';

// The test driver plays the user in the disposable provider. It never uses
// the controller's verification_uri or opens an external browser.
Future<String> _fixture(Uri uri) async {
  final http = HttpClient()..findProxy = (_) => 'DIRECT';
  try {
    final request = await http.getUrl(uri);
    request.followRedirects = false;
    final response = await request.close();
    if (response.statusCode != 200)
      throw const HttpException('Fixture unavailable');
    return await response.transform(utf8.decoder).join();
  } on Exception {
    throw StateError('Cannot reach the disposable sign-in fixture');
  } finally {
    http.close(force: true);
  }
}

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets(
    'Approve at the fake provider, read Overview, restore and forget',
    (t) async {
      final origin = Uri.parse('http://127.0.0.1:18765');
      const sessions = SessionStore();
      final history = RecentControllers();
      addTearDown(history.dispose);
      if (!const bool.fromEnvironment('DISPOSABLE_SIGNIN')) {
        throw StateError('Use tool/test_disposable_signin.sh');
      }
      final health = jsonDecode(await _fixture(origin.resolve('/health')));
      if (health is! Map || health['test_instance'] is! Map) {
        throw StateError('Not a disposable controller');
      }
      await history.load();
      if (history.storageFailed ||
          history.entries.isNotEmpty ||
          await sessions.read(origin) != null) {
        throw StateError('Use a clean disposable emulator');
      }
      addTearDown(() async {
        await sessions.delete(origin);
        final cleanup = RecentControllers();
        await cleanup.forget(origin);
        cleanup.dispose();
      });
      Future<void> waitFor(Finder finder) async {
        for (var i = 0; i < 150 && finder.evaluate().isEmpty; i++) {
          await t.pump(const Duration(milliseconds: 100));
        }
        expect(finder, findsOneWidget);
      }

      app.main();
      await waitFor(find.text('Check sign-in'));
      await t.tap(find.text('Check sign-in'));
      await waitFor(find.text('Sign in'));
      expect(find.text(origin.origin), findsOneWidget);
      await t.tap(find.text('Sign in'));
      final code = find.byKey(const ValueKey('device-user-code'));
      await waitFor(code);
      // Allow one pending poll before the fake account approves the code.
      await t.pump(const Duration(milliseconds: 1500));
      await _fixture(
        origin.replace(
          path: '/_e2e_github/login/device',
          queryParameters: {
            'user_code': t.widget<Text>(code).data!,
            'login': 'e2e-admin',
          },
        ),
      );
      await waitFor(find.text('Needs you'));
      expect(await sessions.read(origin) != null, isTrue);
      await t.pumpWidget(const SizedBox.shrink());
      app.main();
      await waitFor(find.text('Needs you'));
      expect(find.text('Sign in'), findsNothing);
      await t.tap(find.byTooltip('More options').hitTestable());
      await t.pumpAndSettle();
      await t.tap(find.text('Change controller'));
      await t.pumpAndSettle();
      final forget = find.byTooltip('Forget $origin');
      await t.ensureVisible(forget);
      await t.tap(forget);
      await t.pumpAndSettle();
      expect(await sessions.read(origin) == null, isTrue);
      await t.tap(find.text('Cancel'));
      await t.pumpAndSettle();
      expect(find.text('Needs you', skipOffstage: false), findsNothing);
    },
  );
}
