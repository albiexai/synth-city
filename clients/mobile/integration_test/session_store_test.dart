import 'dart:io';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:integration_test/integration_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/recent_controllers.dart';
import 'package:synth_mobile/session_store.dart';

// Exercise the real Keystore, never the network, for synthetic HTTPS origins.
final class _SignOutTransport implements FactoryTransport {
  _SignOutTransport(this.issuer);

  final Uri issuer;
  int requests = 0;
  bool valid = true;

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    requests++;
    valid =
        valid &&
        uri == issuer.resolve(AuthPost.signOut.path) &&
        post != null &&
        post.isEmpty &&
        session == 'synthetic-next';
    return const FactoryResponse(200, []);
  }

  @override
  void close() {}
}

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
        throwsA(
          isA<PlatformException>().having(
            (e) => e.code,
            'code',
            'invalid_arguments',
          ),
        ),
      );
    }
  });

  testWidgets('Keystore replacement and forgetting affect only one origin', (
    _,
  ) async {
    const vault = SessionStore();
    final a = Uri.parse('https://vault-fixture.invalid');
    final b = Uri.parse('https://vault-fixture.invalid:8443');
    final transport = _SignOutTransport(a);
    final client = FactoryClient(transport: transport);
    addTearDown(client.close);
    final factories = RecentControllers(client: client);
    await factories.load();
    expect(factories.storageFailed, isFalse);
    expect(
      factories.entries,
      isEmpty,
      reason: 'Use a fresh disposable emulator',
    );
    addTearDown(() async {
      for (final origin in [a, b]) {
        await vault.delete(origin);
        await factories.forget(origin);
      }
      factories.dispose();
    });
    const id = '6033ba6a-cc31-4153-bfff-7dd22a7802ee';
    await factories.remember(a, 'One', instanceId: id);
    await factories.remember(b, 'Two', instanceId: id);
    await vault.write(PhoneSession(a, 'synthetic-first'));
    await vault.write(PhoneSession(b, 'synthetic-other-port'));
    final same = Uri.parse('https://VAULT-FIXTURE.invalid:443/');
    expect((await vault.read(same))!.tokenFor(a) == 'synthetic-first', isTrue);
    await vault.write(PhoneSession(same, 'synthetic-next'));
    expect((await vault.read(a))!.tokenFor(a) == 'synthetic-next', isTrue);
    await factories.forget(a);
    expect(transport.requests, 1);
    expect(transport.valid, isTrue);
    expect(factories.storageFailed, isFalse);
    expect(factories.entries.single.origin, b);
    expect(await vault.read(a), isNull);
    expect(
      (await vault.read(b))!.tokenFor(b) == 'synthetic-other-port',
      isTrue,
    );
    expect(factories.entries.single.signedIn, isTrue);
    await factories.expire(b);
    expect(factories.storageFailed, isFalse);
    expect(transport.requests, 1);
    expect(await vault.read(b), isNull);
    final reopened = RecentControllers(client: client);
    addTearDown(reopened.dispose);
    await reopened.load();
    expect(reopened.entries.single.origin, b);
    expect(reopened.entries.single.instanceId, id);
    expect(reopened.entries.single.signedIn, isFalse);
  });

  testWidgets('only a synthetic session reaches its disposable issuer', (
    _,
  ) async {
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
      final matches =
          request.headers.value('X-Synth-City-User-Session') ==
          'synthetic-only';
      request.response.write(
        matches
            ? '{"instance":{"name_configured":true,"name":"Fixture"}}'
            : '{}',
      );
      await request.response.close();
    });
    await vault.write(PhoneSession(base, 'synthetic-only'));
    expect(await client.factoryName(base), 'Fixture');
    await vault.delete(base);
    expect(await client.factoryName(base), isNull);
    expect(log, ['GET /api/v1/status', 'GET /api/v1/status']);
  });
}
