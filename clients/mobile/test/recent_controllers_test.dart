import 'dart:async';
import 'dart:convert';

import 'package:flutter/services.dart';
import 'package:flutter_test/flutter_test.dart';
import 'package:synth_mobile/recent_controllers.dart';

import 'recent_history_fixture.dart';

class _Disk {
  Object? data;
  int reads = 0;
  int writes = 0;
  Future<void> Function()? beforeRead;
  Future<void> Function()? beforeWrite;
  final deleted = <String>[];
  Future<void> Function()? beforeDelete;

  Future<void> delete(String origin) async {
    await beforeDelete?.call();
    deleted.add(origin);
  }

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
  final messenger =
      TestWidgetsFlutterBinding.ensureInitialized().defaultBinaryMessenger;
  final a = Uri.parse('https://factory.invalid');
  final b = Uri.parse('https://factory.invalid:8443');
  final old = Uri.parse('https://old.invalid');
  late _Disk disk;
  late RecentControllers history;
  setUp(() {
    disk = _Disk();
    mockShortcutSessions(onDelete: disk.delete);
    messenger.setMockMethodCallHandler(channel, disk.handle);
    history = RecentControllers();
  });
  tearDown(() {
    history.dispose();
    messenger.setMockMethodCallHandler(channel, null);
  });
  List<(Uri, String?)> snapshot(RecentControllers store) => [
    for (final e in store.entries) (e.origin, e.name),
  ];

  test('startup, concurrent mutations and reload cannot clobber history', () async {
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
    final reopened = RecentControllers();
    addTearDown(reopened.dispose);
    await reopened.load();
    expect(snapshot(reopened), snapshot(history));
  });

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
      {'origin': b.toString(), 'name': '北工場'},
    ]);
  });

  test('promotion protects the used origin when the ninth is added', () async {
    final sites = [for (var i = 0; i < 9; i++) Uri.https('site-$i.invalid')];
    for (final site in sites.take(8)) {
      await history.remember(site, null);
    }
    await history.remember(sites.first, 'Oldest reconnected');
    expect(disk.deleted, isEmpty);
    await history.remember(sites.last, 'Newest');
    expect(disk.deleted, [sites[1].toString()]);
    expect(history.entries.map((e) => e.origin), [
      sites[8], sites[0], sites[7], sites[6], sites[5], sites[4], sites[3], sites[2],
    ]);
    final reopened = RecentControllers();
    addTearDown(reopened.dispose);
    await reopened.load();
    expect(snapshot(reopened), snapshot(history));
    expect(disk.data as String, isNot(contains('site-1.invalid')));
  });

  test('stored list projects only safe names and eligible unique origins', () async {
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
      {'origin': loopback.toString(), 'name': {'rich': 'payload'}},
      for (var i = 0; i < 10; i++) {'origin': 'https://more-$i.invalid'},
    ]);
    await history.load();
    expect(history.storageFailed, isFalse);
    expect(snapshot(history), [
      (a, 'North'), (b, null), (loopback, null),
      for (var i = 0; i < 5; i++) (Uri.https('more-$i.invalid'), null),
    ]);

    await history.remember(loopback, 'Debug');
    expect(jsonDecode(disk.data as String), [
      {'origin': loopback.toString(), 'name': 'Debug'},
      {'origin': a.toString(), 'name': 'North'},
      {'origin': b.toString()},
      for (var i = 0; i < 5; i++) {'origin': 'https://more-$i.invalid'},
    ]);
  });

  test('never saves an ineligible address or unsafe display label', () async {
    for (final url in [
      'http://private.invalid:8080', 'http://127.0.0.2',
      'ftp://127.0.0.1', 'https://u:p@bad.invalid',
      'https://bad.invalid/one', 'https://bad.invalid?', 'https://bad.invalid#f',
    ]) {
      await history.remember(Uri.parse(url), 'Private');
    }
    expect(history.entries, isEmpty);
    expect(disk.writes, 0);

    for (final invalid in [
      '', ' ', 'line\nwrap', 'go\u2029away', 'bad\u2066isolate',
      'x' * 129, '<b>Name</b>', 'https://user:pass@private.invalid',
    ]) {
      await history.remember(a, invalid);
      expect(snapshot(history), [(a, null)]);
    }
    expect(jsonDecode(disk.data as String), [{'origin': a.toString()}]);
  });

  test('unreadable history is never mistaken for a fresh installation', () async {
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
    disk.data = jsonEncode([{'origin': old.toString()}]);
    await history.remember(a, 'A');
    expect(history.storageFailed, isFalse);
    expect(snapshot(history), [(a, 'A'), (old, null)]);
  });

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

  test('failed erase stays visible and retryable; failed save stays absent', () async {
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
  });

  test('disposing while a user mutation is queued does not abandon it', () async {
    final store = RecentControllers();
    final update = store.remember(b, 'Chosen');
    store.dispose();
    await update;
    await history.load();
    expect(snapshot(history), [(b, 'Chosen')]);
  });
}
