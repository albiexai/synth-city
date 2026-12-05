import 'dart:async';

import 'package:flutter/foundation.dart';

import 'factory_client.dart';

enum OverviewStatus { loading, current, stale, unavailable, signInRequired }

/// Owns observations for one selected controller. No reads run from build().
class OverviewController extends ChangeNotifier {
  OverviewController(this._client, this._origin, {DateTime Function()? clock})
    : _clock = clock ?? DateTime.now;

  final FactoryClient _client;
  final DateTime Function() _clock;
  Uri _origin;
  Uri get origin => _origin;
  Object get refreshScope => (_client, _origin);
  DateTime now() => _client.now();
  Duration retryIn() => _client.retryIn(_origin);
  String? _factoryName;
  String? get factoryName => _factoryName;
  bool _nameRequested = false;
  Overview? _observation;
  Overview? get observation => _observation;
  DateTime? _lastRead;
  DateTime? get lastRead => _lastRead;
  OverviewStatus _status = OverviewStatus.loading;
  OverviewStatus get status => _status;
  bool _busy = false;
  bool get canRefresh => !_busy && _status != OverviewStatus.signInRequired;
  int _generation = 0;

  // A read from a popped route still belongs to this session. A response
  // from a previous selection of the same URL does not.
  VoidCallback get onSignInRequired {
    final generation = _generation;
    return () => _requireSignIn(generation);
  }

  void _requireSignIn(int generation) {
    if (generation != _generation) return;
    _generation++;
    _busy = false;
    _factoryName = null;
    _observation = null;
    _lastRead = null;
    _status = OverviewStatus.signInRequired;
    notifyListeners();
  }

  void selectOrigin(Uri origin) {
    if (origin == _origin) return;
    _generation++;
    _origin = origin;
    _factoryName = null;
    _nameRequested = false;
    _observation = null;
    _lastRead = null;
    _busy = false;
    _status = OverviewStatus.loading;
    notifyListeners(); // The newly visible origin owns its initial read.
  }

  Future<void> _readName(int generation) async {
    try {
      final name = await _client.factoryName(_origin);
      if (generation != _generation || name == null) return;
      _factoryName = name;
      notifyListeners();
    } on SignInRequired {
      _requireSignIn(generation);
    } on FactoryRateLimited {
      if (generation != _generation) return;
      _nameRequested = false; // Try on a visible refresh after shared backoff.
      notifyListeners();
    } on FactoryReadException {
      // Optional identity: keep the origin alone, without affecting counts.
    }
  }

  Future<void> refresh() async {
    if (!canRefresh) return;
    final generation = _generation;
    _busy = true;
    if (_observation == null) _status = OverviewStatus.loading;
    final read = _client.overview(_origin);
    // Instance metadata is stable for the backend's lifetime. Request it
    // once per selection, without making overview freshness wait for it.
    if (!_nameRequested) {
      _nameRequested = true;
      unawaited(_readName(generation));
    }
    notifyListeners();
    try {
      final value = await read;
      if (generation != _generation) return;
      _observation = value;
      _lastRead = _clock();
      _status = OverviewStatus.current;
    } on SignInRequired {
      _requireSignIn(generation);
    } on FactoryReadException {
      if (generation != _generation) return;
      _status = _observation == null
          ? OverviewStatus.unavailable
          : OverviewStatus.stale;
    } finally {
      if (generation == _generation) {
        _busy = false;
        notifyListeners();
      }
    }
  }

  @override
  void dispose() {
    _generation++;
    _client.close();
    super.dispose();
  }
}
