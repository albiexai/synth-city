import 'dart:async';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/controller_version.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_controller.dart';

import 'factory_fixture.dart';

final class _Health implements FactoryTransport {
  final reads = <Completer<FactoryResponse>>[];

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) {
    expect(uri.path, '/health');
    expect(uri.hasQuery, isFalse);
    expect(session, isNull);
    expect(post, isNull);
    final reply = Completer<FactoryResponse>();
    reads.add(reply);
    return reply.future;
  }

  @override
  void close() {}
}

void main() {
  test('the app supports its own minor and the preceding minor', () {
    for (final version in ['4.5.0', '4.5.99+8', '4.6', 'v4.6.1']) {
      final result = ControllerVersion.read(version, app: '4.6.0+2');
      expect(result.label, version);
      expect(result.notice, isNull);
    }
    for (final version in ['3.99.0', '4.4.99', '4.5.0']) {
      final notice = ControllerVersion.read(version, app: '4.7.2+9').notice!;
      expect(notice.message, contains('4.6 or 4.7'));
      expect(notice.message, contains('Update the controller.'));
    }
    for (final version in ['4.10.0', '5.0.0']) {
      final notice = ControllerVersion.read(version, app: '4.9.9').notice!;
      expect(notice.message, contains('Update the app.'));
    }
    expect(ControllerVersion.read('5.0.1', app: '5.0.0').notice, isNull);
  });

  test('development and unknown versions cannot invent a mismatch', () {
    for (final value in [null, 44, '', '4', '4.x', '4.0.1\ntext', '4.3.2.1']) {
      final result = ControllerVersion.read(value);
      expect(result.label, 'Unknown');
      expect(result.notice, isNull);
    }
    expect(ControllerVersion.read('dev').notice, isNull);
    final development = ControllerVersion.read('3.1.0', app: 'dev');
    expect(development.label, '3.1.0');
    expect(development.notice, isNull);
  });

  test('only the current selection can supply a public version', () async {
    final wire = _Health();
    final origin = Uri.https('one.invalid');
    final client = FactoryClient(
      transport: wire,
      credentialSource: (_) => fail('Public health requested a credential'),
    );
    final controller = OverviewController(client, origin);
    addTearDown(controller.dispose);
    final old = controller.readVersion();
    controller.selectOrigin(Uri.https('two.invalid'));
    final current = controller.readVersion();
    wire.reads.last.complete(ok({'version': '4.6.0'}));
    await current;
    wire.reads.first.complete(ok({'version': '4.2.0'}));
    await old;
    expect(controller.version.label, '4.6.0');
    controller.selectOrigin(origin);
    expect(controller.version.label, 'Unknown');
    for (final reply in [
      ok({'status': 'running'}),
      const FactoryResponse(401, []),
      const FactoryResponse(200, [255]),
    ]) {
      final pending = controller.readVersion();
      wire.reads.last.complete(reply);
      await pending;
      expect(controller.version.label, 'Unknown');
      expect(controller.status, isNot(OverviewStatus.signInRequired));
    }
  });
}
