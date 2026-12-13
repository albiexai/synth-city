import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';

import 'factory_fixture.dart';
import 'overview_campaign_fixture.dart';

typedef _Json = Map<String, Object?>;

final class _Transport implements FactoryTransport {
  late FactoryResponse reply;
  final calls = <({Uri uri, String? auth})>[];

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    calls.add((uri: uri, auth: session));
    return reply;
  }

  @override
  void close() {}
}

const _health = {
  'schema_version': 1,
  'campaign_id': 9,
  'source': 'frozen',
  'as_of': '2026-03-08T02:30:00',
  'item_time': {'timed': 3, 'items': 4},
  'item_time_reason': null,
  'cost': {'value_usd': 5.75, 'coverage': 'partial'},
};

const _finding = {
  'title': 'Queue',
  'reading': 'The **queue** slowed the handoff.',
  'figures': [
    {
      'path': 'flow.queued.median_seconds',
      'label': 'Flow, queued: median',
      'value': '9.0',
      'unit': 'minutes',
      'coverage': 'partial',
      'sample_count': 5,
    },
    {'path': 'flow.merges', 'value': 0, 'unit': 'count'},
  ],
};

const _summary = {
  'snapshot_version_id': 31,
  'snapshot_version': 2,
  'author_role': 'leader',
  'author_label': 'L1',
  'created_at': '2026-03-10T07:00:00+02:00',
  'stale': true,
  'findings': [_finding],
};

void main() {
  final origin = Uri.https('fixture.invalid');
  late _Transport transport;
  late FactoryClient client;
  var now = DateTime.utc(2026, 3, 10);
  final rejected = throwsA(isA<FactoryReadException>());

  setUp(() {
    transport = _Transport();
    client = FactoryClient(transport: transport, now: () => now);
    addTearDown(client.close);
  });

  Future<Campaign> campaign([String status = 'finished']) async {
    transport.reply = liveCampaignPage([
      liveCampaignRow(9, 42, status: status),
    ]);
    final page = await client.campaigns(origin, status: CampaignFilter.live);
    transport.calls.clear();
    return page.items.single;
  }

  for (final status in ['active', 'finishing', 'future_status']) {
    test('$status cannot reach either retrospective endpoint', () async {
      final row = await campaign(status);
      await expectLater(client.campaignHealth(origin, row), rejected);
      await expectLater(client.campaignPace(origin, row), rejected);
      expect(transport.calls, isEmpty);
    });
  }

  test(
    'reads frozen timing and partial cost without a discovery request',
    () async {
      final row = await campaign();
      transport.reply = ok(_health);
      final health = await client.campaignHealth(origin, row);
      expect(transport.calls.single, (
        uri: origin.resolve('/api/v1/factory/campaigns/9/health'),
        auth: null,
      ));
      expect(health.source, 'frozen');
      expect(health.asOf, DateTime.utc(2026, 3, 8, 2, 30));
      expect((health.timed, health.items), (3, 4));
      expect((health.valueUsd, health.costCoverage), (5.75, 'partial'));
    },
  );

  test(
    'keeps recorded zeros distinct from older and absent snapshots',
    () async {
      final row = await campaign();
      transport.reply = ok({
        ..._health,
        'item_time': {'timed': 0, 'items': 0},
        'cost': {'value_usd': 0, 'coverage': 'full'},
      });
      final zero = await client.campaignHealth(origin, row);
      expect((zero.timed, zero.items, zero.valueUsd), (0, 0, 0.0));
      for (final source in ['frozen', 'unavailable']) {
        final reason = source == 'frozen'
            ? 'snapshot_without_item_time'
            : 'no_snapshot';
        transport.reply = ok({
          ..._health,
          'source': source,
          'as_of': null,
          'item_time': null,
          'item_time_reason': reason,
          'cost': {'value_usd': null, 'coverage': 'unavailable'},
        });
        final unknown = await client.campaignHealth(origin, row);
        expect(unknown.source, source);
        expect(unknown.asOf, isNull);
        expect(
          (unknown.timed, unknown.items, unknown.valueUsd),
          (null, null, null),
        );
        expect(unknown.itemTimeReason, reason);
        expect(unknown.costCoverage, 'unavailable');
      }
    },
  );

  test(
    'rejects mismatched identity, unsupported source/schema, and bad metrics',
    () async {
      final row = await campaign();
      for (final changes in <_Json>[
        {'campaign_id': 10},
        {'campaign_id': 9.0},
        {'schema_version': 2},
        {'schema_version': 1.0},
        {'source': 'live'},
        {'source': 'building'},
        {'source': 'next'},
        {
          'source': 'unavailable',
        }, // Must not carry numbers from another snapshot.
        {'as_of': '2026-02-31T12:00:00'},
        {
          'item_time': {'items': 4},
        },
        {
          'item_time': {'items': 2, 'timed': 3},
        },
        {
          'item_time': {'items': -1, 'timed': 0},
        },
        {
          'cost': {'value_usd': 'free', 'coverage': 'full'},
        },
        {
          'cost': {'coverage': 'full'},
        },
      ]) {
        transport.reply = ok({..._health, ...changes});
        await expectLater(client.campaignHealth(origin, row), rejected);
      }
      transport.reply = ok({..._health}..remove('item_time'));
      await expectLater(client.campaignHealth(origin, row), rejected);
    },
  );

  test(
    'latest answered summary retains its own author, version, readings and quotes',
    () async {
      final row = await campaign();
      transport.reply = ok({
        'status': 'open',
        'author_role': 'supervisor',
        'pace_summary': _summary,
      });
      final pace = (await client.campaignPace(origin, row))!;
      expect(transport.calls.single, (
        uri: origin.resolve('/api/v1/agent-teams/campaigns/9/pace-summary'),
        auth: null,
      ));
      expect((pace.authorRole, pace.authorLabel), ('leader', 'L1'));
      expect((pace.snapshotVersionId, pace.snapshotVersion), (31, 2));
      expect(pace.createdAt, DateTime.utc(2026, 3, 10, 5));
      expect(pace.stale, isTrue);
      final finding = pace.findings.single;
      expect(finding.title, 'Queue');
      expect(finding.reading, _finding['reading']);
      final quote = finding.figures.first;
      expect(
        (quote.label, quote.value, quote.unit),
        ('Flow, queued: median', '9.0', 'minutes'),
      );
      expect((quote.coverage, quote.sampleCount), ('partial', 5));
      final fallback = finding.figures.last;
      expect(
        (
          fallback.label,
          fallback.value,
          fallback.coverage,
          fallback.sampleCount,
        ),
        ('flow.merges', '0', null, null),
      );
    },
  );

  test('only an explicit null summary means no stored findings', () async {
    final row = await campaign();
    transport.reply = ok({'status': 'not_requested', 'pace_summary': null});
    expect(await client.campaignPace(origin, row), isNull);
    for (final body in <_Json>[
      {},
      {'status': 'not_requested'},
      {'pace_summary': false},
      {
        'pace_summary': {..._summary, 'snapshot_version_id': 0},
      },
      {
        'pace_summary': {..._summary, 'snapshot_version': '2'},
      },
      {
        'pace_summary': {..._summary, 'stale': null},
      },
      {
        'pace_summary': {..._summary, 'author_label': ''},
      },
      {
        'pace_summary': {..._summary, 'findings': []},
      },
      for (final changes in <_Json>[
        {'reading': null, 'text': 'wrong field'},
        {'title': '   '},
        {
          'figures': [
            {'path': 'flow.merges', 'value': true, 'unit': 'count'},
          ],
        },
      ])
        {
          'pace_summary': {
            ..._summary,
            'findings': [
              {..._finding, ...changes},
            ],
          },
        },
    ]) {
      transport.reply = ok(body);
      await expectLater(client.campaignPace(origin, row), rejected);
    }
    transport.reply = const FactoryResponse(404, []);
    await expectLater(client.campaignPace(origin, row), rejected);
  });

  test('propagates sign-in and shares backoff across both reads', () async {
    final row = await campaign();
    transport.reply = const FactoryResponse(401, []);
    await expectLater(
      client.campaignHealth(origin, row),
      throwsA(isA<SignInRequired>()),
    );
    await expectLater(
      client.campaignPace(origin, row),
      throwsA(isA<SignInRequired>()),
    );
    transport.reply = const FactoryResponse(429, [], retryAfter: '60');
    final limited = throwsA(isA<FactoryRateLimited>());
    await expectLater(client.campaignPace(origin, row), limited);
    await expectLater(client.campaignHealth(origin, row), limited);
    expect(transport.calls, hasLength(3));
    now = now.add(const Duration(minutes: 1));
    transport.reply = ok(_health);
    expect((await client.campaignHealth(origin, row)).timed, 3);
  });
}
