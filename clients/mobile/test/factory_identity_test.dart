import 'dart:async';
import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/overview_controller.dart';

import 'overview_campaign_fixture.dart';

FactoryResponse _json(Object? value) =>
    FactoryResponse(200, utf8.encode(jsonEncode(value)));

FactoryResponse _named(String name) => _json({
  'instance': {'name_configured': true, 'name': name},
});

final _overview = _json({
  'schema_version': 1,
  'generated_at': '2026-12-05T12:00:00Z',
  'counts': {
    'total': 4,
    'attention': 0,
    'review': 0,
    'active': 4,
    'queued': 0,
    'finished': 0,
    'unknown': 0,
  },
});

class _Wire implements FactoryTransport {
  _Wire(this.status);
  final FutureOr<FactoryResponse> Function() status;
  final statusReads = <(Uri, String?)>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    switch (uri.path) {
      case '/api/v1/status':
        statusReads.add((uri, session));
        return status();
      case '/api/v1/factory/overview':
        return _overview;
      case campaignListPath:
        return liveCampaignPage(const []);
      default:
        throw StateError('Unexpected read: $uri');
    }
  }

  @override
  void close() {}
}

void main() {
  final origin = Uri.https('factory.invalid');
  final endpoint = origin.resolve('/api/v1/status');

  test('reads the selected display field from plain public status', () async {
    const name = '北工場 · A very long name kept intact for accessibility';
    var instance = <String, Object?>{
      'name_configured': true,
      'name': name,
      'short_hostname': 'north',
      'hostname': 'north.private.invalid',
      'accent': 'red',
    };
    final wire = _Wire(() => _json({'instance': instance}));
    final client = FactoryClient(transport: wire);
    addTearDown(client.close);

    expect(await client.factoryName(origin), name);
    expect(wire.statusReads, [(endpoint, null)]);
    instance['name_configured'] = false;
    expect(await client.factoryName(origin), 'north');
    instance = {'name': 'not configured', 'short_hostname': 'legacy'};
    expect(await client.factoryName(origin), 'legacy');
  });

  test('missing or unsafe identity does not expose unrelated fields', () async {
    Object? instance;
    final wire = _Wire(
      () => _json({
        if (instance != null) 'instance': instance,
        'name': 'not an instance name',
        'environment': {'hostname': 'private.invalid'},
      }),
    );
    final client = FactoryClient(transport: wire);
    addTearDown(client.close);
    for (final invalid in <Object?>[
      null,
      ['not an instance'],
      {'hostname': 'full.private.invalid'},
      {'name_configured': 'true', 'name': 'wrong flag', 'short_hostname': 'x'},
      {'name_configured': true, 'short_hostname': 'not the configured name'},
      {'name_configured': true, 'name': 7},
      {'name_configured': true, 'name': ' \t '},
      {'name_configured': false, 'name': 'ignore', 'short_hostname': '   '},
      {'short_hostname': 'unexpected\nsecond line'},
      {'short_hostname': 'misleading\u202ealias'},
    ]) {
      instance = invalid;
      expect(await client.factoryName(origin), isNull, reason: '$invalid');
    }
  });

  test('slow identity never holds up counts or the next refresh', () async {
    final pending = Completer<FactoryResponse>();
    final wire = _Wire(() => pending.future);
    final controller = OverviewController(
      FactoryClient(transport: wire),
      origin,
    );
    addTearDown(controller.dispose);
    final names = <String?>[];
    controller.addListener(() => names.add(controller.factoryName));

    final loading = controller.refresh();
    await Future<void>.delayed(Duration.zero);
    expect(controller.observation?.counts['total'], 4);
    expect(controller.canRefresh, isTrue);
    expect(controller.factoryName, isNull);
    await controller.refresh();
    pending.complete(_named('North'));
    await loading;
    await Future<void>.delayed(Duration.zero);
    expect(names.last, 'North');
    await controller.refresh();
    expect(wire.statusReads, [(endpoint, null)]);
    controller.selectOrigin(Uri.https('south.invalid'));
    expect(controller.factoryName, isNull);
  });

  test('unavailable status leaves counts live without polling it', () async {
    final wire = _Wire(() => const FactoryResponse(503, []));
    final controller = OverviewController(
      FactoryClient(transport: wire),
      origin,
    );
    addTearDown(controller.dispose);

    await controller.refresh();
    await controller.refresh();
    expect(controller.status, OverviewStatus.current);
    expect(controller.observation?.counts['total'], 4);
    expect(controller.factoryName, isNull);
    expect(wire.statusReads, [(endpoint, null)]);
  });

  test('late labels and denials cannot cross origin selections', () async {
    final pending = <Completer<FactoryResponse>>[];
    final wire = _Wire(() {
      final next = Completer<FactoryResponse>();
      pending.add(next);
      return next.future;
    });
    final controller = OverviewController(
      FactoryClient(transport: wire),
      origin,
    );
    addTearDown(controller.dispose);

    await controller.refresh();
    final south = Uri.https('south.invalid');
    controller.selectOrigin(south);
    await controller.refresh();
    controller.selectOrigin(origin);
    await controller.refresh();
    pending[2].complete(_named('Current'));
    await Future<void>.delayed(Duration.zero);
    pending[0].complete(_named('Same URL, older selection'));
    pending[1].complete(const FactoryResponse(401, []));
    await Future<void>.delayed(Duration.zero);
    expect(controller.factoryName, 'Current');
    expect(controller.status, OverviewStatus.current);
    expect(wire.statusReads, [
      (endpoint, null),
      (south.resolve('/api/v1/status'), null),
      (endpoint, null),
    ]);
  });

  test('status denial clears the session, even after counts arrive', () async {
    final pending = Completer<FactoryResponse>();
    final wire = _Wire(() => pending.future);
    final controller = OverviewController(
      FactoryClient(transport: wire),
      origin,
    );
    addTearDown(controller.dispose);

    await controller.refresh();
    expect(controller.status, OverviewStatus.current);
    pending.complete(const FactoryResponse(401, []));
    await Future<void>.delayed(Duration.zero);
    expect(controller.status, OverviewStatus.signInRequired);
    expect(controller.observation, isNull);
    expect(controller.lastRead, isNull);
    expect(controller.canRefresh, isFalse);
  });

  test(
    'a name arriving after another route required sign-in is ignored',
    () async {
      final pending = Completer<FactoryResponse>();
      final wire = _Wire(() => pending.future);
      final controller = OverviewController(
        FactoryClient(transport: wire),
        origin,
      );
      addTearDown(controller.dispose);
      await controller.refresh();
      controller.onSignInRequired();
      pending.complete(_named('Private'));
      await Future<void>.delayed(Duration.zero);
      expect(controller.status, OverviewStatus.signInRequired);
      expect(controller.factoryName, isNull);
    },
  );

  test('status rate limit shares the gate and retries after backoff', () async {
    var now = DateTime.utc(2026, 12, 5);
    var reply = const FactoryResponse(429, [], retryAfter: '60');
    final wire = _Wire(() => reply);
    final client = FactoryClient(transport: wire, now: () => now);
    final controller = OverviewController(client, origin);
    addTearDown(controller.dispose);
    await controller.refresh();
    await Future<void>.delayed(Duration.zero);
    expect(controller.status, OverviewStatus.current);
    expect(controller.factoryName, isNull);
    await expectLater(
      client.overview(origin),
      throwsA(isA<FactoryRateLimited>()),
    );
    now = now.add(const Duration(seconds: 60));
    reply = _named('Recovered');
    await controller.refresh();
    await Future<void>.delayed(Duration.zero);
    expect(controller.factoryName, 'Recovered');
  });
}
