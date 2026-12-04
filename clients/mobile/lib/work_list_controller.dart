import 'dart:collection';

import 'package:flutter/foundation.dart';

import 'factory_client.dart';

enum WorkRead { firstPage, nextPage }

/// One route owns one controller; changing filters starts a new result set.
class WorkListController extends ChangeNotifier {
  WorkListController(
    this._client,
    this._origin, {
    required String category,
    int? teamId,
    required this.onSignInRequired,
  }) : _category = category,
       _teamId = teamId;

  final FactoryClient _client;
  final Uri _origin;
  final VoidCallback onSignInRequired;
  final _items = <WorkItem>[];
  late final items = UnmodifiableListView(_items);

  String _category;
  String get category => _category;
  int? _teamId;
  int? get teamId => _teamId;
  String? _nextCursor;
  int? _total;
  int? get total => _total;
  WorkRead? _pending;
  WorkRead? get pending => _pending;
  WorkRead? _failed;
  WorkRead? get failed => _failed;
  bool _unknownTeam = false;
  bool get unknownTeam => _unknownTeam;
  bool _signInRequired = false;
  bool get signInRequired => _signInRequired;
  bool get canRefresh => _pending == null && !_signInRequired;
  bool get hasMore => _nextCursor != null;

  int _generation = 0;
  bool _disposed = false;

  Future<void> selectFilter({required String category, int? teamId}) async {
    if (_signInRequired || (_category == category && _teamId == teamId)) return;
    _generation++;
    _category = category;
    _teamId = teamId;
    _clearResults();
    await _read(WorkRead.firstPage);
  }

  void _clearResults() {
    _items.clear();
    _nextCursor = null;
    _total = null;
    _unknownTeam = false;
    _failed = null;
  }

  Future<void> refresh() async {
    if (canRefresh) await _read(WorkRead.firstPage);
  }

  Future<void> loadMore() async {
    if (canRefresh && hasMore && _failed != WorkRead.firstPage) {
      await _read(WorkRead.nextPage);
    }
  }

  Future<void> _read(WorkRead mode) async {
    final generation = _generation;
    _pending = mode;
    notifyListeners();
    try {
      final page = await _client.workItems(
        _origin,
        category: _category,
        teamId: _teamId,
        cursor: mode == WorkRead.firstPage ? null : _nextCursor,
      );
      if (generation != _generation) return;
      if (mode == WorkRead.firstPage) _items.clear();
      _items.addAll(page.items);
      _total = page.total;
      _nextCursor = page.nextCursor;
      _unknownTeam = false;
      _failed = null;
    } on SignInRequired {
      // A 401 is about the controller session, not this filter or route.
      if (!_disposed) {
        _generation++;
        _clearResults();
        _pending = null;
        _signInRequired = true;
        notifyListeners();
      }
      onSignInRequired();
    } on UnknownTeam {
      if (generation != _generation) return;
      _clearResults();
      _unknownTeam = true;
    } on FactoryReadException {
      if (generation == _generation) {
        _unknownTeam = false;
        _failed = mode;
      }
    } finally {
      if (generation == _generation) {
        _pending = null;
        notifyListeners();
      }
    }
  }

  @override
  void dispose() {
    _disposed = true;
    _generation++;
    super.dispose();
  }
}
