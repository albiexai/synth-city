import 'dart:async';
import 'dart:convert';
import 'dart:io';

import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/work_list_controller.dart';

final class _Read {
  _Read(this.uri);
  final Uri uri;
  final response = Completer<FactoryResponse>();

  void fail(int status) => response.complete(FactoryResponse(status, const []));

  void page(int id, {String? next}) {
    final fixtures = jsonDecode(
      File(
        '../../backend/tests/factory/fixtures/v1-p04/work-items.json',
      ).readAsStringSync(),
    );
    final data = fixtures['active']['response'];
    final team = int.tryParse(uri.queryParameters['team_id'] ?? '');
    data['items'][0]['item']['id'] = id;
    if (team != null) data['items'][0]['team']['id'] = team;
    data['filters']['team_id'] = team;
    data['has_more'] = next != null;
    data['next_cursor'] = next;
    response.complete(FactoryResponse(200, utf8.encode(jsonEncode(data))));
  }
}

final class _Transport implements FactoryTransport {
  final requests = StreamController<_Read>();
  late final _calls = StreamIterator(requests.stream);
  int reads = 0;

  @override
  Future<FactoryResponse> get(Uri uri, {String? authorization}) {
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
  late WorkListController work;
  late int signInRequests;
  late bool disposed;

  setUp(() {
    transport = _Transport();
    final client = FactoryClient(transport: transport);
    signInRequests = 0;
    disposed = false;
    work = WorkListController(
      client,
      Uri.https('controller.invalid'),
      category: 'active',
      onSignInRequired: () => signInRequests++,
    );
    addTearDown(() {
      if (!disposed) work.dispose();
      client.close();
    });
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
