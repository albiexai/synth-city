import 'dart:convert';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/campaign_list_controller.dart';
import 'package:synth_mobile/factory_client.dart';

typedef _Json = Map<String, Object?>;

_Json _row(int id, {String status = 'active'}) => {
  'id': id,
  'team': {'id': 42, 'name': 'Fixture team'},
  'selector': 'label:mobile',
  'status': status,
  'started_at': '2026-03-08T02:30:00',
  'finished_at': null,
  'merged': {
    'value': 34,
    'reason': null,
    'coverage': 'partial',
    'unknown_count': 2,
    'reasons': ['unread_outcome'],
  },
  'in_scope': {'value': 63, 'coverage': 'full', 'unknown_count': 0},
  'repositories': [],
  'repositories_unknown_reason': null,
  'source': {'kind': 'live', 'as_of': '2026-03-09T12:15:00.001'},
};

FactoryResponse _json(_Json data) =>
    FactoryResponse(200, utf8.encode(jsonEncode(data)));

_Json _page(
  List<_Json> rows, {
  int live = 1,
  int finished = 0,
  bool finishedPage = false,
  String? next,
}) => {
  'schema_version': 1,
  'generated_at': '2026-03-10T00:00:00',
  'campaigns': rows,
  'total': finishedPage ? finished : live,
  'counts': {'live': live, 'finished': finished},
  'has_more': next != null,
  'next_cursor': next,
};

final class _Transport implements FactoryTransport {
  final replies = <FactoryResponse>[];
  final requests = <({Uri uri, String? auth})>[];
  void Function()? onRead;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) async {
    requests.add((uri: uri, auth: session));
    onRead?.call();
    return replies.removeAt(0);
  }

  @override
  void close() {}
}

void main() {
  final origin = Uri.https('fixture.invalid');
  late _Transport transport;
  late FactoryClient client;
  late CampaignListController list;
  late int signIns;
  late bool disposed;

  setUp(() {
    transport = _Transport();
    signIns = 0;
    disposed = false;
    client = FactoryClient(transport: transport);
    list = CampaignListController(
      client,
      origin,
      onSignInRequired: () => signIns++,
    );
    addTearDown(() {
      if (!disposed) list.dispose();
      client.close();
    });
  });

  Future<Campaign> parse(_Json row) async {
    transport.replies.add(_json(_page([row])));
    return (await client.campaigns(
      origin,
      status: CampaignFilter.live,
    )).items.single;
  }

  test('reads live values, their coverage, and naive UTC timestamps', () async {
    final campaign = await parse(_row(17, status: 'finishing'));
    expect(campaign.id, 17);
    expect(campaign.teamId, 42);
    expect(campaign.teamName, 'Fixture team');
    expect(campaign.selector, 'label:mobile');
    expect(campaign.status, CampaignStatus.finishing);
    expect(campaign.startedAt, DateTime.utc(2026, 3, 8, 2, 30));
    expect(campaign.startedAt.isUtc, isTrue);
    expect(campaign.finishedAt, isNull);
    expect(campaign.source!.kind, 'live');
    expect(campaign.source!.asOf, DateTime.utc(2026, 3, 9, 12, 15, 0, 1));
    expect(campaign.merged.value, 34);
    expect(campaign.merged.coverage, 'partial');
    expect(campaign.merged.unknownCount, 2);
    expect(campaign.merged.reasons, ['unread_outcome']);
    expect(campaign.inScope.value, 63);
    expect(campaign.inScope.unknownCount, 0);
  });

  test('uses the frozen as_of rather than storage or finish time', () async {
    final campaign = await parse({
      ..._row(3, status: 'finished'),
      'finished_at': '2026-03-10T13:00:00',
      'source': {
        'kind': 'frozen',
        'as_of': '2026-03-10T06:00:00-03:00',
        'frozen_at': '2026-03-10T14:00:00',
      },
    });
    expect(campaign.status, CampaignStatus.finished);
    expect(campaign.source!.kind, 'frozen');
    expect(campaign.source!.asOf, DateTime.utc(2026, 3, 10, 9));
    expect(campaign.finishedAt, DateTime.utc(2026, 3, 10, 13));
  });

  for (final reason in [
    'not_read_yet',
    'no_snapshot',
    'before_recording',
    'future_controller_reason',
  ]) {
    test('absent count source preserves $reason without an as-of', () async {
      final campaign = await parse({
        ..._row(9),
        'source': null,
        'merged': {'value': null, 'reason': reason, 'unknown_count': 7},
        'in_scope': {
          'value': null,
          'reason': 'scope_unavailable',
          'unknown_count': 11,
        },
      });
      expect(campaign.source, isNull);
      expect(campaign.merged.value, isNull);
      expect(campaign.merged.reason, reason);
      expect(campaign.merged.unknownCount, 7);
      expect(campaign.inScope.value, isNull);
      expect(campaign.inScope.reason, 'scope_unavailable');
      expect(campaign.inScope.unknownCount, 11);
    });
  }

  test(
    'retired team, future status and absent measures stay unknown',
    () async {
      final campaign = await parse({
        ..._row(6, status: 'future_status'),
        'team': null,
        'merged': null,
        'in_scope': null,
        'source': null,
      });
      expect(campaign.teamName, isNull);
      expect(campaign.status, CampaignStatus.unknown);
      expect(campaign.merged.value, isNull);
      expect(campaign.inScope.value, isNull);
      expect(campaign.inScope.unknownCount, isNull);
    },
  );

  test(
    'rejects inconsistent pagination instead of losing later cards',
    () async {
      transport.replies.add(
        _json({
          ..._page([_row(1)]),
          'has_more': true,
        }),
      );
      await expectLater(
        client.campaigns(origin, status: CampaignFilter.live),
        throwsA(isA<FactoryReadException>()),
      );
    },
  );

  test(
    'exhausts live pages before switching to the first finished page',
    () async {
      const cursor = 'a&status=finished+#% 雪';
      transport.replies.addAll([
        _json(_page([_row(7)], next: cursor, live: 2, finished: 2)),
        _json(_page([_row(9, status: 'finishing')], live: 2, finished: 2)),
        _json(
          _page(
            [_row(8, status: 'finished')],
            live: 2,
            finished: 2,
            finishedPage: true,
            next: 'older',
          ),
        ),
        _json(
          _page(
            [_row(6, status: 'finished')],
            live: 2,
            finished: 2,
            finishedPage: true,
          ),
        ),
      ]);
      await list.refresh();
      expect(list.items.map((row) => row.id), [7]);
      expect(list.total, 4);
      await list.loadMore();
      expect(list.items.map((row) => row.id), [7, 9]);
      expect(list.hasMore, isTrue);
      await list.loadMore();
      await list.loadMore();
      expect(list.items.map((row) => row.id), [7, 9, 8, 6]);
      expect(list.hasMore, isFalse);
      expect(list.failed, isNull);
      expect(transport.requests.map((r) => r.uri.queryParameters), [
        {'limit': '25', 'status': 'live'},
        {'limit': '25', 'status': 'live', 'cursor': cursor},
        {'limit': '25', 'status': 'finished'},
        {'limit': '25', 'status': 'finished', 'cursor': 'older'},
      ]);
      for (final request in transport.requests) {
        expect(request.uri.origin, origin.origin);
        expect(request.uri.path, '/api/v1/factory/campaigns');
        expect(request.uri.fragment, isEmpty);
        expect(request.auth, isNull);
      }
    },
  );

  test('opens on finished campaigns if there are no live campaigns', () async {
    transport.replies.addAll([
      _json(_page([], live: 0, finished: 1)),
      _json(
        _page(
          [_row(4, status: 'finished')],
          live: 0,
          finished: 1,
          finishedPage: true,
        ),
      ),
    ]);
    await list.refresh();
    expect(list.items.single.status, CampaignStatus.finished);
    expect(list.total, 1);
    expect(list.hasMore, isFalse);
  });

  test('campaign finishing during pagination does not appear twice', () async {
    transport.replies.addAll([
      _json(_page([_row(7)], finished: 1)),
      _json(
        _page(
          [_row(7, status: 'finished'), _row(2, status: 'finished')],
          live: 0,
          finished: 2,
          finishedPage: true,
        ),
      ),
    ]);
    await list.refresh();
    await list.loadMore();
    expect(list.items.map((row) => row.id), [7, 2]);
    expect(list.total, 2);
  });

  test(
    'preserves the full window and cursor on failure or interruption',
    () async {
      transport.replies.addAll([
        _json(_page([_row(1)], finished: 2)),
        _json(
          _page(
            [_row(2, status: 'finished')],
            finished: 2,
            finishedPage: true,
            next: 'old-finished',
          ),
        ),
      ]);
      await list.refresh();
      await list.loadMore();
      final lastRead = list.lastRead;
      transport.replies.addAll([
        _json(_page([_row(3)], live: 2, next: 'fresh-live')),
        const FactoryResponse(503, []),
      ]);
      await list.refresh();
      expect(
        transport.requests.last.uri.queryParameters['cursor'],
        'fresh-live',
      );
      expect(list.failed, CampaignRead.firstPage);
      expect(list.items.map((row) => row.id), [1, 2]);
      expect(list.lastRead, lastRead);
      await list.loadMore();
      expect(transport.requests, hasLength(4));

      var visible = true;
      transport.onRead = () => visible = false;
      transport.replies.add(_json(_page([_row(3)], live: 2, next: 'hidden')));
      await list.refresh(isVisible: () => visible);
      expect(transport.requests, hasLength(5));
      expect(list.items.map((row) => row.id), [1, 2]);
      expect(list.lastRead, lastRead);

      transport.onRead = null;
      transport.replies.addAll([
        _json(_page([_row(3)], live: 2, next: 'new-live')),
        _json(_page([_row(4)], live: 2, finished: 1)),
      ]);
      await list.refresh();
      expect(transport.requests.last.uri.queryParameters['cursor'], 'new-live');
      expect(list.items.map((row) => row.id), [3, 4]);
      expect(list.failed, isNull);
      expect(list.hasMore, isTrue);
    },
  );

  test(
    'next-page retry obeys the shared origin cooldown and reuses cursor',
    () async {
      var now = DateTime.utc(2026, 3, 10);
      final gated = FactoryClient(transport: transport, now: () => now);
      final controller = CampaignListController(
        gated,
        origin,
        onSignInRequired: () => signIns++,
      );
      addTearDown(gated.close);
      addTearDown(controller.dispose);
      transport.replies.addAll([
        _json(_page([_row(1)], live: 2, next: 'next-live')),
        const FactoryResponse(429, [], retryAfter: '60'),
      ]);
      await controller.refresh();
      await controller.loadMore();
      expect(controller.failed, CampaignRead.nextPage);
      expect(controller.items.single.id, 1);
      expect(gated.retryIn(origin), const Duration(minutes: 1));
      await controller.loadMore();
      await expectLater(
        gated.overview(origin),
        throwsA(isA<FactoryRateLimited>()),
      );
      expect(transport.requests, hasLength(2));
      now = now.add(const Duration(minutes: 1));
      transport.replies.add(_json(_page([_row(2)], live: 2)));
      await controller.loadMore();
      expect(transport.requests.last.uri, transport.requests[1].uri);
      expect(controller.items.map((row) => row.id), [1, 2]);
      expect(controller.failed, isNull);
    },
  );

  test('401 clears loaded campaigns and prevents future reads', () async {
    transport.replies.addAll([
      _json(_page([_row(6)], live: 2, next: 'next')),
      const FactoryResponse(401, []),
    ]);
    await list.refresh();
    await list.loadMore();
    await list.refresh();
    expect(signIns, 1);
    expect(list.signInRequired, isTrue);
    expect(list.canRefresh, isFalse);
    expect(list.items, isEmpty);
    expect(list.total, isNull);
    expect(list.lastRead, isNull);
    expect(list.hasMore, isFalse);
    expect(transport.requests, hasLength(2));
  });

  test('401 from a popped campaign route still revokes the session', () async {
    transport.onRead = () {
      list.dispose();
      disposed = true;
    };
    transport.replies.add(const FactoryResponse(401, []));
    await list.refresh();
    expect(signIns, 1);
  });
}
