import 'dart:async';
import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/factory_client.dart';
import 'package:synth_mobile/recent_controllers.dart';

const _id = '6033ba6a-cc31-4153-bfff-7dd22a7802ee';

class _Disk implements FactoryTransport {
  Object? data;
  int reads = 0;
  int writes = 0;
  Future<void> Function()? beforeRead;
  Future<void> Function()? beforeWrite;
  final deleted = <String>[];
  Future<void> Function()? beforeDelete;

  final sessions = <String, String>{};
  final sessionReads = <String>[];
  final requests = <Uri>[];
  bool validSignOut = true;
  Future<void> Function()? beforeSessionRead;
  Future<void> Function()? beforeResponse;

  Future<Object?> handleSession(MethodCall call) async {
    final key = call.arguments['origin'] as String;
    switch (call.method) {
      case 'read':
        sessionReads.add(key);
        await beforeSessionRead?.call();
        return sessions[key];
      case 'delete':
        await beforeDelete?.call();
        deleted.add(key);
        sessions.remove(key);
        return null;
      default:
        throw StateError('Unexpected session operation');
    }
  }

  @override
  Future<FactoryResponse> request(
    Uri uri, {
    String? session,
    Map<String, Object?>? post,
  }) async {
    requests.add(uri);
    // Never print or record session values, even on a failed assertion.
    validSignOut =
        validSignOut &&
        session != null &&
        session == sessions[uri.origin] &&
        post != null &&
        post.isEmpty;
    await beforeResponse?.call();
    return const FactoryResponse(200, []);
  }

  @override
  void close() {}

  Future<Object?> handle(MethodCall call) async {
    switch (call.method) {
      case 'read':
        reads++;
        await beforeRead?.call();
        return data;
      case 'write':
        writes++;
        await beforeWrite?.call();
        data = call.arguments as String;
        return null;
      default:
        throw StateError('Unexpected storage operation');
    }
  }
}

void main() {
  const channel = MethodChannel('synth_mobile/recent_controllers');
  const sessions = MethodChannel('synth_mobile/sessions');
  final messenger =
      TestWidgetsFlutterBinding.ensureInitialized().defaultBinaryMessenger;
  final a = Uri.parse('https://factory.invalid');
  final b = Uri.parse('https://factory.invalid:8443');
  final old = Uri.parse('https://old.invalid');
  late _Disk disk;
  late FactoryClient client;
  late DateTime now;
  late RecentControllers history;
  setUp(() {
    disk = _Disk();
    now = DateTime.utc(2026, 12, 14, 12).toLocal();
    client = FactoryClient(transport: disk, now: () => now);
    messenger.setMockMethodCallHandler(sessions, disk.handleSession);
    messenger.setMockMethodCallHandler(channel, disk.handle);
    history = RecentControllers(client: client);
  });
  tearDown(() {
    history.dispose();
    client.close();
    messenger.setMockMethodCallHandler(sessions, null);
    messenger.setMockMethodCallHandler(channel, null);
    expect(disk.validSignOut, isTrue);
  });
  List<(Uri, String?)> snapshot(RecentControllers store) => [
    for (final e in store.entries) (e.origin, e.name),
  ];
  Future<RecentControllers> reopen() async {
    final reopened = RecentControllers(client: client);
    addTearDown(reopened.dispose);
    await reopened.load();
    return reopened;
  }

  test(
    'legacy rows migrate without guessed dates or auth, and observations preserve order',
    () async {
      disk.data = jsonEncode([
        {'origin': a.origin, 'name': 'A'},
        {
          'origin': b.origin,
          'name': 'B',
          'counts': {'review': 5},
        },
      ]);
      await history.load();
      expect(disk.writes, 0);
      for (final entry in history.entries) {
        expect(entry.signedIn, isFalse);
        expect(entry.instanceId, isNull);
        expect(entry.addedAt, isNull);
        expect(entry.lastSeenAt, isNull);
      }
      await history.observe(b, signedIn: true);
      expect(snapshot(history), [(a, 'A'), (b, 'B')]);
      expect(jsonDecode(disk.data as String), [
        {'origin': a.origin, 'name': 'A', 'sign_in_state': 'signed_out'},
        {
          'origin': b.origin,
          'name': 'B',
          'sign_in_state': 'signed_in',
          'last_seen_at': now.toUtc().toIso8601String(),
        },
      ]);
      final reopened = await reopen();
      expect(reopened.entries.last.signedIn, isTrue);
      now = now.add(const Duration(minutes: 5));
      await reopened.observe(b, signedIn: false);
      expect(reopened.entries.last.signedIn, isFalse);
      expect(reopened.entries.last.lastSeenAt, now.toUtc());
      expect(disk.sessionReads, isEmpty);
      expect(disk.deleted, isEmpty);
      expect(disk.requests, isEmpty);
    },
  );

  test(
    'verified identity and UTC times survive promotion, reload and sign-out',
    () async {
      final added = now.toUtc();
      await history.remember(a, 'A', instanceId: _id.toUpperCase());
      await history.remember(b, 'B');
      now = now.add(const Duration(minutes: 20, microseconds: 1));
      await history.remember(a, null, instanceId: _id);
      expect((jsonDecode(disk.data as String) as List).first, {
        'origin': a.origin,
        'name': 'A',
        'instance_id': _id,
        'sign_in_state': 'signed_in',
        'added_at': added.toIso8601String(),
        'last_seen_at': now.toUtc().toIso8601String(),
      });
      final reopened = await reopen();
      final saved = reopened.entries.first;
      expect(saved.instanceId, _id);
      expect(saved.signedIn, isTrue);
      expect(saved.addedAt, added);
      expect(saved.lastSeenAt, now.toUtc());
      await reopened.remember(a, null);
      expect(reopened.entries.first.signedIn, isFalse);
      expect(reopened.entries.first.instanceId, _id);
      expect(reopened.entries.first.addedAt, added);
    },
  );

  test(
    'malformed metadata cannot promote a row or leak into later writes',
    () async {
      disk.data = jsonEncode([
        {
          'origin': a.origin,
          'instance_id': '6033ba6a-cc31-1153-bfff-7dd22a7802ee',
          'sign_in_state': true,
          'added_at': '2026-02-31T12:00:00.000Z',
          'last_seen_at': '2026-12-01T10:00:00',
        },
        {
          'origin': b.origin,
          'instance_id': {'private': 'data'},
          'sign_in_state': 'unknown',
          'added_at': 42,
          'last_seen_at': ['bad'],
        },
      ]);
      await history.remember(old, null, instanceId: 'not-an-id');
      expect(
        history.entries.every((e) => !e.signedIn && e.instanceId == null),
        isTrue,
      );
      expect((jsonDecode(disk.data as String) as List).skip(1), [
        {'origin': a.origin, 'sign_in_state': 'signed_out'},
        {'origin': b.origin, 'sign_in_state': 'signed_out'},
      ]);
    },
  );

  test(
    'startup, concurrent mutations and reload cannot clobber history',
    () async {
      disk.data = jsonEncode([
        {'origin': old.toString(), 'name': 'Previous'},
      ]);
      final reading = Completer<void>();
      final writing = Completer<void>();
      final releaseRead = Completer<void>();
      final releaseWrite = Completer<void>();
      disk.beforeRead = () {
        reading.complete();
        return releaseRead.future;
      };
      disk.beforeWrite = () {
        disk.beforeWrite = null;
        writing.complete();
        return releaseWrite.future;
      };

      final updates = Future.wait([
        history.remember(a, 'A'), // No explicit load yet.
        history.load(),
        history.remember(b, 'B'),
        history.forget(a),
        history.remember(old, null),
      ]);
      await reading.future;
      expect(disk.writes, 0);
      releaseRead.complete();
      await writing.future;
      expect(snapshot(history), [(old, 'Previous')]);
      expect(disk.writes, 1);
      releaseWrite.complete();
      await updates;

      expect(disk.reads, 1);
      expect(snapshot(history), [(old, 'Previous'), (b, 'B')]);
      disk.beforeRead = null;
      final reopened = await reopen();
      expect(snapshot(reopened), snapshot(history));
    },
  );

  test('equivalent origins deduplicate, not names or adjacent ports', () async {
    await history.remember(a, '  北工場  ');
    final same = Uri.parse('HTTPS://FACTORY.INVALID:443/');
    await history.remember(same, null);
    expect(snapshot(history), [(a, '北工場')]);
    expect(disk.writes, 1);

    await history.remember(b, '北工場');
    await history.remember(same, 'Renamed');
    expect(snapshot(history), [(a, 'Renamed'), (b, '北工場')]);
    expect(disk.deleted, isEmpty);
    await history.forget(same);
    await history.forget(a);
    expect(disk.deleted, [a.toString()]);
    expect(disk.writes, 4);
    expect(snapshot(history), [(b, '北工場')]);
    expect(jsonDecode(disk.data as String), [
      {
        'origin': b.toString(),
        'name': '北工場',
        'sign_in_state': 'signed_out',
        'added_at': now.toUtc().toIso8601String(),
        'last_seen_at': now.toUtc().toIso8601String(),
      },
    ]);
  });

  test('promotion protects the used origin when the ninth is added', () async {
    final sites = [for (var i = 0; i < 9; i++) Uri.https('site-$i.invalid')];
    for (final site in sites.take(8)) {
      await history.remember(site, null);
    }
    disk.sessions[sites[1].origin] = 'synthetic-evicted';
    disk.beforeResponse = () async => throw TimeoutException('offline');
    await history.remember(sites.first, 'Oldest reconnected');
    expect(disk.deleted, isEmpty);
    await history.remember(sites.last, 'Newest');
    expect(disk.requests, [sites[1].resolve(AuthPost.signOut.path)]);
    expect(history.storageFailed, isFalse);
    expect(disk.deleted, [sites[1].toString()]);
    expect(history.entries.map((e) => e.origin), [
      sites[8],
      sites[0],
      sites[7],
      sites[6],
      sites[5],
      sites[4],
      sites[3],
      sites[2],
    ]);
    final reopened = await reopen();
    expect(snapshot(reopened), snapshot(history));
    expect(disk.data as String, isNot(contains('site-1.invalid')));
  });

  test(
    'stored list projects only safe names and eligible unique origins',
    () async {
      final loopback = Uri.parse('http://127.0.0.1:18765');
      disk.data = jsonEncode([
        null,
        {'origin': true},
        for (final url in [
          'https://user:credential@bad.invalid',
          'https://bad.invalid/private',
          'https://bad.invalid/child/..',
          'https://bad.invalid?secret',
          'https://bad.invalid#fragment',
          'http://127.0.0.1.example',
          'http://localhost',
          'http://[::1]',
          'https://bad.invalid:65536',
        ])
          {'origin': url, 'name': 'Private'},
        {'origin': a.toString(), 'name': ' North ', 'token': 'private token'},
        {'origin': 'https://factory.invalid:443/', 'name': 'Duplicate'},
        {'origin': b.toString(), 'name': 'spoof\u202ealias'},
        {
          'origin': loopback.toString(),
          'name': {'rich': 'payload'},
        },
        for (var i = 0; i < 10; i++) {'origin': 'https://more-$i.invalid'},
      ]);
      await history.load();
      expect(history.storageFailed, isFalse);
      expect(snapshot(history), [
        (a, 'North'),
        (b, null),
        (loopback, null),
        for (var i = 0; i < 5; i++) (Uri.https('more-$i.invalid'), null),
      ]);

      await history.remember(loopback, 'Debug');
      expect(jsonDecode(disk.data as String), [
        {
          'origin': loopback.toString(),
          'name': 'Debug',
          'sign_in_state': 'signed_out',
          'added_at': now.toUtc().toIso8601String(),
          'last_seen_at': now.toUtc().toIso8601String(),
        },
        {
          'origin': a.toString(),
          'name': 'North',
          'sign_in_state': 'signed_out',
        },
        {'origin': b.toString(), 'sign_in_state': 'signed_out'},
        for (var i = 0; i < 5; i++)
          {'origin': 'https://more-$i.invalid', 'sign_in_state': 'signed_out'},
      ]);
    },
  );

  test('never saves an ineligible address or unsafe display label', () async {
    for (final url in [
      'http://private.invalid:8080',
      'http://127.0.0.2',
      'ftp://127.0.0.1',
      'https://u:p@bad.invalid',
      'https://bad.invalid/one',
      'https://bad.invalid?',
      'https://bad.invalid#f',
    ]) {
      await history.remember(Uri.parse(url), 'Private');
    }
    expect(history.entries, isEmpty);
    expect(disk.writes, 0);

    for (final invalid in [
      '',
      ' ',
      'line\nwrap',
      'go\u2029away',
      'bad\u2066isolate',
      'x' * 129,
      '<b>Name</b>',
      'https://user:pass@private.invalid',
    ]) {
      await history.remember(a, invalid);
      expect(snapshot(history), [(a, null)]);
    }
    expect(
      (jsonDecode(disk.data as String) as List).single,
      isNot(contains('name')),
    );
  });

  test(
    'unreadable history is never mistaken for a fresh installation',
    () async {
      disk.beforeRead = () async => throw PlatformException(code: 'storage');
      await history.remember(a, 'Too early');
      expect(history.storageFailed, isTrue);
      expect(disk.writes, 0);
      disk.beforeRead = null;
      for (final unreadable in ['{', '{"future_format":{}}', 42]) {
        disk.data = unreadable;
        await history.remember(a, 'Too early');
        expect(history.storageFailed, isTrue);
        expect(disk.data, unreadable);
        expect(disk.writes, 0);
      }
      disk.data = jsonEncode([
        {'origin': old.toString()},
      ]);
      await history.remember(a, 'A');
      expect(history.storageFailed, isFalse);
      expect(snapshot(history), [(a, 'A'), (old, null)]);
    },
  );

  test(
    'removal awaits the stored origin’s sign-out, then erases locally before forgetting',
    () async {
      await history.remember(a, 'A', instanceId: _id);
      await history.remember(b, 'B', instanceId: _id);
      disk.sessions[a.origin] = 'synthetic-one';
      disk.sessions[b.origin] = 'synthetic-two';
      final sent = Completer<void>();
      final response = Completer<void>();
      disk.beforeResponse = () {
        sent.complete();
        return response.future;
      };
      disk.beforeWrite = () async {
        expect(disk.deleted, [a.origin]);
        expect(disk.sessions.keys, [b.origin]);
      };
      final removal = history.forget(Uri.parse('https://FACTORY.INVALID:443/'));
      final lateObservation = history.observe(a, signedIn: true);
      await sent.future;
      expect(disk.sessionReads, [a.origin]);
      expect(disk.requests, [a.resolve(AuthPost.signOut.path)]);
      expect(disk.deleted, isEmpty);
      expect(snapshot(history), [(b, 'B'), (a, 'A')]);
      response.complete();
      await removal;
      await lateObservation;
      expect(history.storageFailed, isFalse);
      expect(snapshot(history), [(b, 'B')]);
      expect(disk.writes, 3);
      expect(snapshot(await reopen()), [(b, 'B')]);
    },
  );

  test(
    'a locked session store leaves removal retryable, an offline issuer does not',
    () async {
      await history.remember(a, 'A');
      disk.sessions[a.origin] = 'synthetic-legacy';
      disk.beforeSessionRead = () async =>
          throw PlatformException(code: 'storage');
      await history.forget(a);
      expect(history.storageFailed, isTrue);
      expect(history.entries.single.origin, a);
      expect(disk.requests, isEmpty);
      expect(disk.deleted, isEmpty);
      disk.beforeSessionRead = null;
      disk.beforeResponse = () async => throw TimeoutException('offline');
      await history.forget(a);
      expect(history.storageFailed, isFalse);
      expect(disk.requests, [a.resolve(AuthPost.signOut.path)]);
      expect(disk.deleted, [a.origin]);
      expect(history.entries, isEmpty);
    },
  );

  test(
    '401 deletes only the refused session without sign-out or promotion',
    () async {
      await history.remember(a, 'A', instanceId: _id);
      await history.remember(b, 'B', instanceId: _id);
      disk.sessions[a.origin] = 'synthetic-one';
      disk.sessions[b.origin] = 'synthetic-two';
      final seen = now.toUtc();
      now = now.add(const Duration(hours: 1));
      await history.expire(a);
      expect(disk.sessionReads, isEmpty);
      expect(disk.requests, isEmpty);
      expect(disk.deleted, [a.origin]);
      expect(disk.sessions.keys, [b.origin]);
      final reopened = await reopen();
      expect(snapshot(reopened), [(b, 'B'), (a, 'A')]);
      expect(reopened.entries.first.signedIn, isTrue);
      expect(reopened.entries.last.signedIn, isFalse);
      expect(reopened.entries.last.lastSeenAt, seen);
      expect(reopened.entries.last.instanceId, _id);
    },
  );

  test(
    '401 clears an orphan even before a failed history read, without creating an entry',
    () async {
      disk.sessions[a.origin] = 'synthetic-orphan';
      disk.beforeRead = () async => throw PlatformException(code: 'storage');
      await history.expire(a);
      expect(history.storageFailed, isTrue);
      expect(disk.sessions, isEmpty);
      disk.beforeRead = null;
      await history.expire(a);
      expect(history.storageFailed, isFalse);
      expect(history.entries, isEmpty);
      expect(disk.requests, isEmpty);
      expect(disk.writes, 0);
    },
  );

  test(
    '401 reports local deletion failures and can retry a signed-out row',
    () async {
      await history.remember(a, 'A');
      disk.beforeDelete = () async => throw PlatformException(code: 'storage');
      await history.expire(a);
      expect(history.storageFailed, isTrue);
      disk.beforeDelete = null;
      await history.expire(a);
      expect(history.storageFailed, isFalse);
      expect(disk.deleted, [a.origin]);
      expect(history.entries.single.signedIn, isFalse);
      expect(disk.requests, isEmpty);
    },
  );

  test('failed session deletion keeps the shortcut until a retry', () async {
    await history.remember(a, 'A');
    await history.remember(b, 'B');
    final original = disk.data;
    disk.beforeDelete = () async => throw PlatformException(code: 'storage');
    await history.forget(b);
    expect(history.storageFailed, isTrue);
    expect(snapshot(history), [(b, 'B'), (a, 'A')]);
    expect(disk.data, original);
    expect(disk.writes, 2);

    disk.beforeDelete = null;
    await history.forget(b);
    expect(history.storageFailed, isFalse);
    expect(disk.deleted, [b.toString()]);
    expect(snapshot(history), [(a, 'A')]);
  });

  test('a failed eviction does not replace the oldest shortcut', () async {
    disk.data = jsonEncode([
      for (var i = 0; i < 7; i++) {'origin': 'https://site-$i.invalid'},
      {'origin': old.toString()},
    ]);
    final original = disk.data;
    disk.beforeDelete = () async => throw MissingPluginException();
    await history.remember(a, 'A');
    expect(history.storageFailed, isTrue);
    expect(history.entries.last.origin, old);
    expect(disk.writes, 0);
    expect(disk.data, original);

    disk.beforeDelete = null;
    await history.remember(a, 'A');
    expect(history.storageFailed, isFalse);
    expect(disk.deleted, [old.toString()]);
    expect(history.entries.first.origin, a);
    expect(history.entries.map((e) => e.origin), isNot(contains(old)));
  });

  test(
    'failed erase stays visible and retryable; failed save stays absent',
    () async {
      await history.remember(a, 'A');
      final original = disk.data;
      disk.beforeWrite = () async => throw PlatformException(code: 'storage');
      await history.forget(a);
      expect(disk.deleted, [a.toString()]);
      expect(history.storageFailed, isTrue);
      expect(snapshot(history), [(a, 'A')]);
      expect(disk.data, original);
      await history.remember(b, 'B');
      expect(snapshot(history), [(a, 'A')]);
      expect(disk.data, original);
      disk.beforeWrite = null;
      await history.forget(a);
      expect(history.storageFailed, isFalse);
      expect(history.entries, isEmpty);
      expect(jsonDecode(disk.data as String), isEmpty);
    },
  );

  test(
    'disposing while a user mutation is queued does not abandon it',
    () async {
      final store = RecentControllers(client: client);
      final update = store.remember(b, 'Chosen');
      store.dispose();
      await update;
      await history.load();
      expect(snapshot(history), [(b, 'Chosen')]);
    },
  );
}
