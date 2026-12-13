import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/work_list_controller.dart';

import 'work_scope_fixture.dart';

final class _Read {
  _Read(this.uri);
  final Uri uri;
  final response = Completer<FactoryResponse>();

  void fail(int status) => response.complete(FactoryResponse(status, const []));

  void page(int id, {String? next, int? campaign}) {
    final fixtures = jsonDecode(
      File(
        '../../backend/tests/factory/fixtures/v1-p04/work-items.json',
      ).readAsStringSync(),
    );
    final category = uri.queryParameters['category']!;
    final data = fixtures[category == 'all' ? 'active' : category]['response'];
    data['filters']['category'] = category;
    final team = int.tryParse(uri.queryParameters['team_id'] ?? '');
    data['items'][0]['item']['id'] = id;
    if (team != null) data['items'][0]['team']['id'] = team;
    data['filters']['team_id'] = team;
    if (campaign != null) {
      // The filter echo can be correct even when the projection is not.
      data['filters']['campaign_id'] = int.parse(uri.queryParameters['campaign_id']!);
      data['campaign'] = {'id': campaign, 'selector': 'milestone:release', 'done': 2, 'in_scope': 7};
    }
    data['has_more'] = next != null;
    data['next_cursor'] = next;
    response.complete(FactoryResponse(200, utf8.encode(jsonEncode(data))));
  }
}

final class _Transport implements FactoryTransport {
  final requests = StreamController<_Read>();
  late final _calls = StreamIterator(requests.stream);
  int reads = 0;
  bool captureDiscovery = false;

  @override
  Future<FactoryResponse> request(Uri uri, {String? session, Map<String, Object?>? post}) {
    if (uri.path.endsWith('/campaigns') && !captureDiscovery) {
      return Future.value(liveCampaigns());
    }
    reads++;
    final call = _Read(uri);
    requests.add(call);
    return call.response.future;
  }

  Future<_Read> next() async {
    if (!await _calls.moveNext()) throw StateError('Transport closed');
    return _calls.current;
  }

  @override
  void close() {
    unawaited(_calls.cancel());
    unawaited(requests.close());
  }
}

void main() {
  late _Transport transport;
  late FactoryClient client;
  late WorkListController work;
  late int signInRequests;
  late bool disposed;

  WorkListController open({
    String category = 'active',
    bool startAllTime = false,
    int? campaignId,
  }) => WorkListController(
    client,
    Uri.https('controller.invalid'),
    category: category,
    startAllTime: startAllTime,
    campaignId: campaignId,
    onSignInRequired: () => signInRequests++,
  );

  Future<_Read> nextList(Map<String, String> query) async {
    final read = await transport.next();
    expect(read.uri.path, '/api/v1/factory/work-items');
    expect(read.uri.queryParameters, query);
    return read;
  }

  setUp(() {
    transport = _Transport();
    client = FactoryClient(transport: transport);
    signInRequests = 0;
    disposed = false;
    work = open();
    addTearDown(() {
      if (!disposed) work.dispose();
      client.close();
    });
  });

  test('only an unambiguous active or finishing campaign for this team can scope its work', () async {
    transport.captureDiscovery = true;
    for (final (team, row, next, expected) in [
      (null, liveCampaign(9), 'more-live', null),
      (null, liveCampaign(8, status: 'finishing'), null, 8),
      (2, liveCampaign(7, team: 3), null, null), // Old server ignored team_id.
      (2, liveCampaign(7, team: null), null, null),
      (2, liveCampaign(7, status: 'finished'), null, null),
      (2, liveCampaign(7, status: 'new_status'), null, null),
      (2, liveCampaign(7), null, 7),
    ]) {
      work.selectFilter(category: 'active', teamId: team);
      final read = work.refresh();
      final lookup = await transport.next();
      expect(lookup.uri.path, '/api/v1/factory/campaigns');
      expect(lookup.uri.queryParameters, {
        'status': 'live', 'limit': '1', if (team != null) 'team_id': '$team',
      });
      lookup.response.complete(liveCampaigns(rows: [row], next: next));
      final list = await transport.next();
      expect(list.uri.queryParameters, {
        'category': 'active',
        if (team != null) 'team_id': '$team',
        if (expected != null) 'campaign_id': '$expected',
      });
      list.page(1, next: 'more-work', campaign: expected);
      await read;
      expect(work.campaign?.id, expected);
      expect(work.canChooseScope, expected != null);
    }

    final more = work.loadMore();
    final tail = await transport.next();
    expect(tail.uri.queryParameters, {
      'category': 'active', 'team_id': '2', 'campaign_id': '7', 'cursor': 'more-work',
    });
    tail.page(2, campaign: 7);
    await more;
    expect(work.items.map((row) => row.id), [1, 2]);
    expect(work.campaign!.id, 7);
  });

  test('a factory-wide tile stays all time despite one live campaign', () async {
    transport.captureDiscovery = true;
    final list = open(category: 'attention', startAllTime: true);
    addTearDown(list.dispose);
    final read = list.refresh();
    final lookup = await transport.next();
    expect(lookup.uri.path, '/api/v1/factory/campaigns');
    expect(lookup.uri.queryParameters, {'status': 'live', 'limit': '1'});
    lookup.response.complete(liveCampaigns(rows: [liveCampaign(7)]));
    (await nextList({'category': 'attention'})).page(93);
    await read;
    expect(list.allTime, isTrue);
    expect(list.canChooseScope, isTrue);
    expect(list.campaign, isNull);
    expect(list.items.map((row) => row.id), [93]);
  });

  for (final (id, item) in [(7, 31), (11, 64)]) {
    test('campaign $id stays exact across categories and scope switches', () async {
      transport.captureDiscovery = true;
      final list = open(category: 'all', campaignId: id);
      addTearDown(list.dispose);
      final first = list.refresh();
      (await nextList({'category': 'all', 'campaign_id': '$id'})).page(item, campaign: id);
      await first;
      expect(list.items.single.id, item);
      expect(list.campaign!.id, id);

      list.selectFilter(category: 'attention');
      final attention = list.refresh();
      (await nextList({'category': 'attention', 'campaign_id': '$id'})).page(item, campaign: id);
      await attention;
      list.selectScope(allTime: true);
      final wide = list.refresh();
      (await nextList({'category': 'attention'})).page(93);
      await wide;
      expect(list.items.single.id, 93);
      expect(list.campaign, isNull);

      list.selectScope(allTime: false);
      final back = list.refresh();
      (await nextList({'category': 'attention', 'campaign_id': '$id'})).page(item, campaign: id);
      await back;
      expect(list.items.single.id, item);
      expect(list.campaign!.id, id);

      list.selectFilter(category: 'attention', teamId: 3);
      final team = list.refresh();
      final discovery = await transport.next();
      expect(discovery.uri.path, '/api/v1/factory/campaigns');
      expect(discovery.uri.queryParameters, {'status': 'live', 'limit': '1', 'team_id': '3'});
      discovery.response.complete(liveCampaigns(rows: [liveCampaign(29, team: 3)]));
      (await nextList({'category': 'attention', 'team_id': '3', 'campaign_id': '29'}))
          .page(86, campaign: 29);
      await team;
      expect(list.campaign!.id, 29);
      expect(list.items.single.id, 86);
    });
  }

  test('an incorrect campaign on either page never publishes its rows', () async {
    transport.captureDiscovery = true;
    final list = open(campaignId: 11);
    addTearDown(list.dispose);
    const head = {'category': 'active', 'campaign_id': '11'};
    const tail = {...head, 'cursor': 'second'};

    final wrongHead = list.refresh();
    (await nextList(head)).page(71, campaign: 7);
    await wrongHead;
    expect(list.failed, WorkRead.firstPage);
    expect(list.campaign, isNull);
    expect(list.items, isEmpty);

    final first = list.refresh();
    (await nextList(head)).page(51, campaign: 11, next: 'second');
    await first;
    final wrongTail = list.loadMore();
    (await nextList(tail)).page(72, campaign: 7);
    await wrongTail;
    expect(list.failed, WorkRead.nextPage);
    expect(list.campaign!.id, 11);
    expect(list.items.map((row) => row.id), [51]);

    final retry = list.loadMore();
    (await nextList(tail)).fail(401);
    await retry;
    expect(signInRequests, 1);
    expect(list.signInRequired, isTrue);
    expect(list.campaign, isNull);
    expect(list.items, isEmpty);
    expect(list.lastRead, isNull);
  });

  test('a cursor cannot join a campaign head to an all-time tail', () async {
    transport.captureDiscovery = true;
    final initial = work.refresh();
    (await transport.next()).response.complete(liveCampaigns(rows: [liveCampaign(7)]));
    (await transport.next()).page(1, next: 'scoped', campaign: 7);
    await initial;
    final more = work.loadMore();
    final tail = await transport.next();
    expect(tail.uri.queryParameters['campaign_id'], '7');
    tail.page(2);
    final replacement = await transport.next();
    expect(work.items, isEmpty);
    expect(replacement.uri.queryParameters, {'category': 'active'});
    replacement.page(3);
    await more;
    expect(work.items.single.id, 3);
    expect(work.campaign, isNull);
    expect(work.canChooseScope, isFalse);
  });

  test('a hidden or superseded discovery starts no work list', () async {
    transport.captureDiscovery = true;
    var visible = true;
    final read = work.refresh(isVisible: () => visible);
    final lookup = await transport.next();
    visible = false;
    lookup.response.complete(liveCampaigns(rows: [liveCampaign(7)]));
    await read;
    expect(transport.reads, 1);
    expect(work.lastRead, isNull);

    final old = work.refresh();
    final stale = await transport.next();
    work.selectFilter(category: 'active', teamId: 3);
    stale.response.complete(liveCampaigns(rows: [liveCampaign(7)]));
    await old;
    expect(transport.reads, 2);
    expect(work.campaign, isNull);
  });

  test('discovery and the Work list share the retry deadline', () async {
    transport.captureDiscovery = true;
    final read = work.refresh();
    (await transport.next()).response.complete(const FactoryResponse(429, [], retryAfter: '90'));
    await read;
    await work.refresh();
    expect(transport.reads, 1);
    expect(work.failed, WorkRead.firstPage);
    expect(work.items, isEmpty);
  });

  test('a 401 during campaign discovery revokes even a new team selection', () async {
    transport.captureDiscovery = true;
    final pending = work.refresh();
    final lookup = await transport.next();
    work.selectFilter(category: 'active', teamId: 3);
    lookup.fail(401);
    await pending;
    expect(work.signInRequired, isTrue);
    expect(work.canChooseScope, isFalse);
    expect(signInRequests, 1);
    expect(transport.reads, 1);
  });

  test('changing team discards loaded work and its late next page', () async {
    final initial = work.refresh();
    (await transport.next()).page(1, next: 'old cursor');
    await initial;
    final oldPage = work.loadMore();
    final lateReply = await transport.next();
    work.selectFilter(category: 'active', teamId: 7);
    await work.refresh();
    expect(work.items, isEmpty);
    expect(work.total, isNull);
    expect(work.hasMore, isFalse);
    expect(transport.reads, 2, reason: 'Finish the previous read first.');
    lateReply.page(2);
    await oldPage;
    final switched = work.refresh();
    final firstOfTeam = await transport.next();
    expect(firstOfTeam.uri.queryParameters['team_id'], '7');
    expect(firstOfTeam.uri.queryParameters.containsKey('cursor'), isFalse);
    firstOfTeam.page(8, next: 'new cursor');
    await switched;
    expect(work.items.map((item) => item.id), [8]);
    final more = work.loadMore();
    final nextOfTeam = await transport.next();
    expect(nextOfTeam.uri.queryParameters['cursor'], 'new cursor');
    nextOfTeam.page(9);
    await more;
    expect(work.items.map((item) => item.id), [8, 9]);
  });

  test(
    'retry resumes the failed operation without dropping earlier pages',
    () async {
      const cursor = 'a+/=& %字';
      final initial = work.refresh();
      (await transport.next()).page(10, next: cursor);
      await initial;
      final more = work.loadMore();
      final refused = await transport.next();
      expect(refused.uri.queryParameters['cursor'], cursor);
      refused.fail(503);
      await more;
      expect(work.failed, WorkRead.nextPage);
      expect(work.items.single.id, 10);
      final retry = work.loadMore();
      final retried = await transport.next();
      expect(retried.uri, refused.uri);
      retried.page(11);
      await retry;
      expect(work.failed, isNull);
      expect(work.hasMore, isFalse);

      final stale = work.refresh();
      (await transport.next()).fail(503);
      await stale;
      expect(work.items.map((item) => item.id), [10, 11]);
      expect(work.failed, WorkRead.firstPage);
      final fresh = work.refresh();
      final refreshed = await transport.next();
      expect(refreshed.uri.queryParameters.containsKey('cursor'), isFalse);
      refreshed.page(42);
      await fresh;
      expect(work.failed, isNull);
      expect(work.items.single.id, 42);
    },
  );

  test('401 from an older filter revokes the newly selected filter', () async {
    final old = work.refresh();
    final refused = await transport.next();
    work.selectFilter(category: 'active', teamId: 1);
    await work.refresh();
    refused.fail(401);
    await old;
    await work.refresh();
    expect(transport.reads, 1);
    expect(signInRequests, 1);
    expect(work.items, isEmpty);
    expect(work.total, isNull);
    expect(work.canRefresh, isFalse);
  });

  test(
    'failed or hidden window refresh keeps the last complete pages',
    () async {
      final first = work.refresh();
      (await transport.next()).page(1, next: 'old cursor');
      await first;
      final more = work.loadMore();
      (await transport.next()).page(2, next: 'further');
      await more;
      final lastRead = work.lastRead;

      final failed = work.refresh();
      (await transport.next()).page(3, next: 'new cursor');
      final second = await transport.next();
      expect(second.uri.queryParameters['cursor'], 'new cursor');
      second.fail(503);
      await failed;
      expect(work.items.map((row) => row.id), [1, 2]);
      expect(work.lastRead, lastRead);
      expect(work.failed, WorkRead.firstPage);

      var visible = true;
      final interrupted = work.refresh(isVisible: () => visible);
      final head = await transport.next();
      visible = false;
      head.page(4, next: 'hidden');
      await interrupted;
      expect(transport.reads, 5);
      expect(work.items.map((row) => row.id), [1, 2]);
      expect(work.lastRead, lastRead);
    },
  );

  test('401 from a popped route still revokes the owning session', () async {
    final pending = work.refresh();
    final refused = await transport.next();
    work.dispose();
    disposed = true;
    refused.fail(401);
    await pending;
    expect(signInRequests, 1);
  });
}
