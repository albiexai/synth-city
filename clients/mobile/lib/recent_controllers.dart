import 'dart:collection';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

import 'factory_client.dart';
import 'session_store.dart';

@immutable
class RecentController {
  const RecentController(this.origin, this.name);

  final Uri origin;
  final String? name;
}

/// Device-local MRU. Never contacts a controller or chooses an active origin.
class RecentControllers extends ChangeNotifier {
  static const _channel = MethodChannel('synth_mobile/recent_controllers');
  static const _sessions = SessionStore();
  static const _limit = 8;
  static final _unsafeLabel = RegExp(r'[\p{C}\u2028\u2029<>]|://', unicode: true);

  List<RecentController> _entries = const [];
  bool _storageFailed = false;
  bool _loaded = false;
  bool _disposed = false;
  Future<void> _pending = Future<void>.value();

  List<RecentController> get entries => _entries;
  bool get storageFailed => _storageFailed;

  static Uri? _origin(Object? raw) {
    if (raw is! String || raw.length > 2048) return null;
    try {
      final origin = FactoryClient.parseOrigin(raw);
      return FactoryClient.allowsRead(origin) ? origin : null;
    } on FormatException {
      return null;
    }
  }

  static String? _label(Object? raw) {
    if (raw is! String || raw.length > 128 || _unsafeLabel.hasMatch(raw)) {
      return null;
    }
    final label = raw.trim();
    return label.isEmpty ? null : label;
  }

  static List<RecentController> _decode(Object? data) {
    if (data == null) return const [];
    if (data is! String || data.length > 32 * 1024) {
      throw const FormatException('Invalid shortcut history');
    }
    final rows = jsonDecode(data);
    if (rows is! List) throw const FormatException('Invalid shortcut history');
    final seen = <Uri>{};
    final entries = <RecentController>[];
    for (final row in rows) {
      if (row is! Map) continue;
      final origin = _origin(row['origin']);
      if (origin == null || !seen.add(origin)) continue;
      entries.add(RecentController(origin, _label(row['name'])));
      if (entries.length == _limit) break;
    }
    return UnmodifiableListView(entries);
  }

  Future<void> load() => _enqueue();

  Future<void> remember(Uri origin, String? name) {
    final key = _origin(origin.toString());
    if (key == null) return Future<void>.value();
    final label = _label(name);
    return _enqueue(() async {
      final index = _entries.indexWhere((e) => e.origin == key);
      // A late or unavailable identity must not drop a known display name.
      final previous = index < 0 ? null : _entries[index];
      final effectiveName = label ?? previous?.name;
      if (index == 0 && effectiveName == previous?.name) return;
      // Only a new origin can evict a shortcut. Keep it retryable until its
      // session has been erased, just as for an explicit forget.
      if (index < 0 && _entries.length == _limit) {
        await _sessions.delete(_entries.last.origin);
      }
      await _write([
        RecentController(key, effectiveName),
        ..._entries.where((e) => e.origin != key).take(_limit - 1),
      ]);
    });
  }

  Future<void> forget(Uri origin) {
    final key = _origin(origin.toString());
    if (key == null) return Future<void>.value();
    return _enqueue(() async {
      final index = _entries.indexWhere((e) => e.origin == key);
      if (index < 0) return;
      await _sessions.delete(key);
      await _write([..._entries]..removeAt(index));
    });
  }

  // Read before the first mutation, even when it races startup. An unreadable
  // snapshot is not an empty history: abort and retry the read on the next call.
  Future<void> _enqueue([Future<void> Function()? mutate]) =>
      _pending = _pending.then((_) async {
        try {
          if (!_loaded) {
            final entries = _decode(await _channel.invokeMethod<Object?>('read'));
            _loaded = true;
            _publish(entries, failed: false);
          }
          if (mutate != null) await mutate();
        } on PlatformException {
          _publish(_entries, failed: true);
        } on MissingPluginException {
          _publish(_entries, failed: true);
        } on FormatException {
          _publish(_entries, failed: true);
        }
      });

  Future<void> _write(List<RecentController> next) async {
    await _channel.invokeMethod<void>(
      'write',
      jsonEncode([
        for (final entry in next)
          {'origin': entry.origin.toString(), if (entry.name != null) 'name': entry.name},
      ]),
    );
    // Publish only committed data, including removals. A failed forget stays
    // visible and retryable; never claim an address has been erased on disk.
    _publish(UnmodifiableListView(next), failed: false);
  }

  void _publish(List<RecentController> next, {required bool failed}) {
    if (identical(_entries, next) && _storageFailed == failed) return;
    _entries = next;
    _storageFailed = failed;
    if (!_disposed) notifyListeners();
  }

  @override
  void dispose() {
    _disposed = true;
    super.dispose();
  }
}
