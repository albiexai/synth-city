import 'dart:convert';
import 'dart:io';

import 'package:flutter/material.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/factory_pairing.dart';
import 'package:synth_mobile/main.dart' as app;
import 'package:synth_mobile/recent_controllers.dart';
import 'package:synth_mobile/session_store.dart';

// The test driver plays the user in the disposable provider. It never uses
// the controller's verification_uri or opens an external browser.
Future<void> _fixture(Uri uri) async {
  final http = HttpClient()
    ..connectionTimeout = const Duration(seconds: 10)
    ..findProxy = (_) => 'DIRECT';
  try {
    final request = await http.getUrl(uri);
    request.followRedirects = false;
    final response = await request.close();
    if (response.statusCode != HttpStatus.ok) {
      throw const HttpException('Fixture unavailable');
    }
    if (uri.path == '/health') {
      final health = jsonDecode(await response.transform(utf8.decoder).join());
      if (health is! Map || health['test_instance'] is! Map) {
        throw StateError('Not a disposable controller');
      }
    } else {
      await response.drain<void>();
    }
  } on Exception {
    throw StateError('Cannot reach the disposable sign-in fixture');
  } finally {
    http.close(force: true);
  }
}

typedef _Counts = ({int attention, int review});

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();
  testWidgets(
    'Sign in to two disposable factories, restore, switch and remove them',
    (t) async {
      final first = Uri.parse('http://127.0.0.1:18765');
      final second = Uri.parse('http://127.0.0.1:18766');
      final origins = [first, second];
      const sessions = SessionStore();
      if (!const bool.fromEnvironment('DISPOSABLE_SIGNIN')) {
        throw StateError('Use tool/test_disposable_signin.sh');
      }
      final client = FactoryClient();
      addTearDown(client.close);
      final instances = <String>{};
      for (final origin in origins) {
        await _fixture(origin.resolve('/health'));
        final status = await client.authStatus(origin);
        if (status == null ||
            !status.enabled ||
            !status.deviceFlow ||
            !instances.add(status.instanceId)) {
          throw StateError('Use two distinct disposable sign-in controllers');
        }
        if (await sessions.read(origin) != null) {
          throw StateError('Use a clean disposable emulator');
        }
      }

      Future<void> checkSaved(List<Uri> expected) async {
        final history = RecentControllers(client: client);
        try {
          await history.load();
          expect(history.storageFailed, isFalse);
          expect(
            history.entries.map((entry) => entry.origin),
            unorderedEquals(expected),
          );
        } finally {
          history.dispose();
        }
      }

      await checkSaved([]);
      addTearDown(() async {
        final cleanup = RecentControllers(client: client);
        try {
          for (final origin in origins) {
            await cleanup.forget(origin);
            // A failed flow could leave a session without a saved row.
            await sessions.delete(origin);
          }
        } finally {
          cleanup.dispose();
        }
      });

      Future<void> waitFor(Finder finder, {bool gone = false}) async {
        for (var i = 0; i < 150 && finder.evaluate().isEmpty != gone; i++) {
          await t.pump(const Duration(milliseconds: 100));
        }
        expect(finder, gone ? findsNothing : findsOneWidget);
      }

      Future<void> restart() async {
        await t.pumpWidget(const SizedBox.shrink());
        app.main();
      }

      Future<void> overview(Uri origin) async {
        await waitFor(find.text('Needs you'));
        expect(find.text(origin.origin), findsOneWidget);
        expect(find.text('Read only'), findsNothing);
        expect(await sessions.read(origin) != null, isTrue);
        await t.tap(find.byTooltip('More options').hitTestable());
        await t.pumpAndSettle();
        await t.tap(find.text('About'));
        await t.pumpAndSettle();
        expect(find.textContaining('Controller version '), findsOneWidget);
        expect(find.text('Controller version Unknown'), findsNothing);
        await t.pageBack();
        await t.pumpAndSettle();
      }

      Future<_Counts> signIn(Uri origin, String choice) async {
        await waitFor(find.text('Check sign-in'));
        await t.tap(find.text('Check sign-in'));
        await waitFor(find.text(choice));
        expect(find.text(origin.origin), findsOneWidget);
        await t.ensureVisible(find.text(choice));
        await t.tap(find.text(choice));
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
        await overview(origin);
        // Use the signed-in Overview itself, not another authenticated probe.
        int count(String category) => int.parse(
          t.widget<Text>(find.byKey(ValueKey('count-$category'))).data!,
        );
        return (attention: count('attention'), review: count('review'));
      }

      Future<void> openFactories() async {
        await t.tap(find.byTooltip('More options').hitTestable());
        await t.pumpAndSettle();
        await t.tap(find.text('Factories'));
        await t.pumpAndSettle();
        await waitFor(find.byTooltip('Add factory'));
      }

      Finder row(Uri origin) => find.byKey(ValueKey('factory-$origin'));

      Future<void> checkRow(Uri origin, _Counts counts) async {
        Finder label(String text) =>
            find.descendant(of: row(origin), matching: find.text(text));
        await waitFor(label(origin.origin));
        await waitFor(label('Needs attention ${counts.attention}'));
        expect(label('In review ${counts.review}'), findsOneWidget);
        expect(label('Signed in'), findsOneWidget);
      }

      Future<void> select(Uri origin) async {
        final address = find.text(origin.origin);
        await t.ensureVisible(address);
        await t.tap(address);
        await overview(origin);
      }

      Future<void> remove(Uri origin, {bool cancel = false}) async {
        final action = find.byTooltip('Remove $origin');
        await t.ensureVisible(action);
        await t.tap(action);
        await t.pumpAndSettle();
        expect(find.text('Remove'), findsOneWidget);
        await t.tap(find.text(cancel ? 'Cancel' : 'Remove'));
        await t.pumpAndSettle();
        await waitFor(row(origin), gone: !cancel);
        expect(await sessions.read(origin) != null, cancel);
      }

      app.main();
      final firstCounts = await signIn(first, 'Allow control');
      await checkSaved([first]);
      await restart();
      await overview(first);
      await openFactories();
      await checkRow(first, firstCounts);
      final international = await parseFactoryAddress('https://bücher.example:9443');
      expect(international.origin.origin, 'https://xn--bcher-kva.example:9443');
      await t.tap(find.byTooltip('Add factory'));
      await t.pumpAndSettle();
      await t.enterText(find.byType(TextField), second.origin);
      await t.pumpAndSettle();
      await t.tap(find.text('Check address'));
      await waitFor(find.text('Add this factory?'));
      expect(find.text(second.origin), findsOneWidget);
      await checkSaved([first]);
      await t.tap(find.text('Add'));
      final secondCounts = await signIn(second, 'Read only');

      await restart();
      await waitFor(find.text('Factories'));
      await checkRow(first, firstCounts);
      await checkRow(second, secondCounts);
      await select(first);
      await openFactories();
      await remove(first, cancel: true);
      await checkRow(first, firstCounts);
      await remove(first);
      await checkSaved([second]);
      await checkRow(second, secondCounts);
      await select(second);

      // The sole remaining origin is not the debug default.
      await restart();
      await overview(second);
      await openFactories();
      await remove(second);
      await checkSaved([]);
      expect(find.text('Needs you', skipOffstage: false), findsNothing);
    },
  );
}
