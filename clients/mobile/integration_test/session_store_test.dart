import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/recent_controllers.dart';
import 'package:synth_mobile/session_store.dart';

void main() {
  IntegrationTestWidgetsFlutterBinding.ensureInitialized();

  testWidgets('invalid storage inputs are refused by Android', (_) async {
    const channel = MethodChannel('synth_mobile/sessions');
    for (final origin in [
      'http://example.invalid',
      'https://user@example.invalid',
      'https://example.invalid/path',
      'https://example.invalid?query',
      'https://example.invalid:443',
    ]) {
      await expectLater(
        channel.invokeMethod<String>('read', {'origin': origin}),
        throwsA(isA<PlatformException>().having((e) => e.code, 'code', 'invalid_arguments')),
      );
    }
  });

  testWidgets('Keystore replacement and forgetting affect only one origin', (_) async {
    const vault = SessionStore();
    final factories = RecentControllers();
    final a = Uri.parse('https://vault-fixture.invalid');
    final b = Uri.parse('https://vault-fixture.invalid:8443');
    await factories.load();
    expect(factories.storageFailed, isFalse);
    expect(factories.entries, isEmpty, reason: 'Use a fresh disposable emulator');
    addTearDown(() async {
      for (final origin in [a, b]) {
        await vault.delete(origin);
        await factories.forget(origin);
      }
      factories.dispose();
    });
    await factories.remember(a, 'One');
    await factories.remember(b, 'Two');
    await vault.write(PhoneSession(a, 'synthetic-first'));
    await vault.write(PhoneSession(b, 'synthetic-other-port'));
    final same = Uri.parse('https://VAULT-FIXTURE.invalid:443/');
    expect((await vault.read(same))!.tokenFor(a), 'synthetic-first');
    await vault.write(PhoneSession(same, 'synthetic-next'));
    expect((await vault.read(a))!.tokenFor(a), 'synthetic-next');
    await factories.forget(a);
    expect(factories.storageFailed, isFalse);
    expect(factories.entries.single.origin, b);
    expect(await vault.read(a), isNull);
    expect((await vault.read(b))!.tokenFor(b), 'synthetic-other-port');
  });

  testWidgets('only a synthetic session reaches its disposable issuer', (_) async {
    const vault = SessionStore();
    final server = await HttpServer.bind(InternetAddress.loopbackIPv4, 0);
    final base = Uri.parse('http://127.0.0.1:${server.port}');
    final client = FactoryClient(credentialSource: vault.read);
    addTearDown(() async {
      client.close();
      await server.close(force: true);
      await vault.delete(base);
    });
    final log = <String>[];
    server.listen((request) async {
      log.add('${request.method} ${request.uri.path}');
      final matches = request.headers.value('X-Synth-City-User-Session') ==
          'synthetic-only';
      request.response.write(matches
          ? '{"instance":{"name_configured":true,"name":"Fixture"}}'
          : '{}');
      await request.response.close();
    });
    await vault.write(PhoneSession(base, 'synthetic-only'));
    expect(await client.factoryName(base), 'Fixture');
    await vault.delete(base);
    expect(await client.factoryName(base), isNull);
    expect(log, ['GET /api/v1/status', 'GET /api/v1/status']);
  });
}
