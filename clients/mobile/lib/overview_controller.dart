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
    _observation = null;
    _lastRead = null;
    _status = OverviewStatus.signInRequired;
    notifyListeners();
  }

  void selectOrigin(Uri origin) {
    if (origin == _origin) return;
    _generation++;
    _origin = origin;
    _observation = null;
    _lastRead = null;
    _busy = false;
    _status = OverviewStatus.loading;
    notifyListeners(); // The newly visible origin owns its initial read.
  }

  Future<void> refresh() async {
    if (!canRefresh) return;
    final generation = _generation;
    _busy = true;
    if (_observation == null) _status = OverviewStatus.loading;
    notifyListeners();
    try {
      final value = await _client.overview(_origin);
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
