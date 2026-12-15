import 'dart:collection';
import 'dart:convert';

import 'package:flutter/foundation.dart';
import 'package:flutter/services.dart';

import 'factory_client.dart';
import 'session_store.dart';

@immutable
class RecentController {
  const RecentController(
    this.origin,
    this.name, {
    this.instanceId,
    this.signedIn = false,
    this.phoneDisabled = false,
    this.addedAt,
    this.lastSeenAt,
  });

  final Uri origin;
  final String? name;
  final String? instanceId;

  /// Last observed status, never a substitute for reading the origin's session.
  final bool signedIn;
  final bool phoneDisabled;
  final DateTime? addedAt;
  final DateTime? lastSeenAt;

  Map<String, Object> _toJson() => {
    'origin': origin.toString(),
    'name': ?name,
    'instance_id': ?instanceId,
    'sign_in_state': signedIn ? 'signed_in' : 'signed_out',
    if (phoneDisabled) 'phone_disabled': true,
    'added_at': ?addedAt?.toIso8601String(),
    'last_seen_at': ?lastSeenAt?.toIso8601String(),
  };
}

/// Device-local MRU. Only removing or evicting an entry can contact its origin.
class RecentControllers extends ChangeNotifier {
  RecentControllers({required FactoryClient client}) : _client = client;

  final FactoryClient _client;
  static const _channel = MethodChannel('synth_mobile/recent_controllers');
  static const _sessions = SessionStore();
  static const _limit = 8;
  static final _unsafeLabel = RegExp(
    r'[\p{C}\u2028\u2029<>]|://',
    unicode: true,
  );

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

  static DateTime? _utc(Object? value) {
    if (value is! String || !value.endsWith('Z') || value.length > 27) {
      return null;
    }
    // DateTime.parse silently rolls invalid dates into the next month.
    final canonical = value.length == 20
        ? '${value.substring(0, 19)}.000Z'
        : value;
    final time = DateTime.tryParse(canonical);
    return time?.toIso8601String() == canonical ? time : null;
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
      // Old shortcuts have no timestamps or authentication evidence. Migrate
      // them in place on the next write, without inventing a last visit.
      entries.add(
        RecentController(
          origin,
          _label(row['name']),
          instanceId: FactoryClient.parseInstanceId(row['instance_id']),
          signedIn: row['sign_in_state'] == 'signed_in',
          phoneDisabled: row['phone_disabled'] == true,
          addedAt: _utc(row['added_at']),
          lastSeenAt: _utc(row['last_seen_at']),
        ),
      );
      if (entries.length == _limit) break;
    }
    return UnmodifiableListView(entries);
  }

  Future<void> load() => _enqueue(_load);

  RecentController? get oldestIfFull =>
      _entries.length == _limit ? _entries.last : null;

  /// A public identity is a hint. It cannot grant access or replace a saved address.
  Future<void> add(Uri origin, FactoryAuthStatus status) =>
      _change(origin, (key, index) async {
        if (index >= 0) return;
        final oldest = oldestIfFull;
        if (oldest?.instanceId == status.instanceId) return;
        await _sessions.delete(key);
        if (oldest != null) await _removeSession(oldest.origin);
        final now = _client.now().toUtc();
        await _write([
          RecentController(
            key,
            null,
            instanceId: status.instanceId,
            phoneDisabled: status.enabled && !status.deviceFlow,
            addedAt: now,
            lastSeenAt: now,
          ),
          ..._entries.take(_limit - 1),
        ]);
      });

  Future<void> remember(Uri origin, String? name, {String? instanceId}) {
    final id = FactoryClient.parseInstanceId(instanceId);
    final now = _client.now().toUtc();
    return _change(origin, (key, index) async {
      final previous = index < 0 ? null : _entries[index];
      // A late label must not drop a known name, nor should a replacement
      // factory at the same address inherit the old one's identity.
      final replaced =
          id != null &&
          previous?.instanceId != null &&
          id != previous?.instanceId;
      final label = _label(name) ?? (replaced ? null : previous?.name);
      if (index == 0 &&
          previous != null &&
          previous.name == label &&
          previous.signedIn == (id != null) &&
          (id == null || id == previous.instanceId) &&
          previous.lastSeenAt == now &&
          previous.addedAt != null) {
        return;
      }
      // Only a new origin can evict a shortcut. Keep it retryable until its
      // session has been erased, just as for an explicit forget.
      if (index < 0 && _entries.length == _limit) {
        await _removeSession(_entries.last.origin);
      }
      await _write([
        RecentController(
          key,
          label,
          instanceId: id ?? previous?.instanceId,
          signedIn: id != null,
          addedAt: previous?.addedAt ?? now,
          lastSeenAt: now,
        ),
        ..._entries.where((e) => e.origin != key).take(_limit - 1),
      ]);
    });
  }

  /// A refresh never promotes an entry or re-adds a forgotten address.
  Future<void> observe(Uri origin, {required bool signedIn}) {
    final seen = _client.now().toUtc();
    return _change(
      origin,
      (_, index) => _updateStatus(index, signedIn: signedIn, seen: seen),
    );
  }

  /// A refused session is already invalid. Never send it back to sign out.
  Future<void> expire(Uri origin) => _change(
    origin,
    (_, index) => _updateStatus(index, signedIn: false),
    expireSession: true,
  );

  Future<void> _updateStatus(
    int index, {
    required bool signedIn,
    DateTime? seen,
  }) async {
    if (index < 0) return;
    final entry = _entries[index];
    final lastSeen = seen ?? entry.lastSeenAt;
    if (entry.signedIn == signedIn && entry.lastSeenAt == lastSeen) return;
    await _write(
      [..._entries]
        ..[index] = RecentController(
          entry.origin,
          entry.name,
          instanceId: entry.instanceId,
          phoneDisabled: entry.phoneDisabled && !signedIn,
          addedAt: entry.addedAt,
          lastSeenAt: lastSeen,
          signedIn: signedIn,
        ),
    );
  }

  Future<void> forget(Uri origin) => _change(origin, (key, index) async {
    if (index < 0) return;
    await _removeSession(key);
    await _write([..._entries]..removeAt(index));
  });

  Future<void> _removeSession(Uri origin) async {
    final session = await _sessions.read(origin);
    if (session != null) {
      try {
        await _client.signOut(session);
      } on FactoryReadException {
        // Offline, refused or rate limited: local removal must still proceed.
      }
    }
    await _sessions.delete(origin);
  }

  Future<void> _change(
    Uri origin,
    Future<void> Function(Uri key, int index) mutate, {
    bool expireSession = false,
  }) {
    final key = _origin(origin.toString());
    if (key == null) return Future<void>.value();
    return _enqueue(() async {
      // A 401 must also clear an orphan session if the list is unreadable.
      if (expireSession) await _sessions.delete(key);
      await _load();
      await mutate(key, _entries.indexWhere((e) => e.origin == key));
      if (expireSession) _publish(_entries, failed: false);
    });
  }

  // Read before the first mutation, even when it races startup. An unreadable
  // snapshot is not an empty history: abort and retry the read on the next call.
  Future<void> _load() async {
    // After a failed write, Retry must check the committed history on disk.
    // Never replay a removal or sign-out just to check storage availability.
    if (_loaded && !_storageFailed) return;
    final entries = _decode(await _channel.invokeMethod<Object?>('read'));
    _loaded = true;
    _publish(entries, failed: false);
  }

  Future<void> _enqueue(Future<void> Function() action) =>
      _pending = _pending.then((_) async {
        try {
          await action();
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
      jsonEncode([for (final entry in next) entry._toJson()]),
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
