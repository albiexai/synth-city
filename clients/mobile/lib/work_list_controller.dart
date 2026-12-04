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
  int _loadedPages = 0;
  DateTime? _lastRead;
  DateTime? get lastRead => _lastRead;
  bool _unknownTeam = false;
  bool get unknownTeam => _unknownTeam;
  bool _signInRequired = false;
  bool get signInRequired => _signInRequired;
  bool get eligible => !_unknownTeam && !_signInRequired;
  bool get canRefresh => _pending == null && eligible;
  bool get hasMore => _nextCursor != null;

  int _generation = 0;
  bool _disposed = false;

  void selectFilter({required String category, int? teamId}) {
    if (_signInRequired || (_category == category && _teamId == teamId)) return;
    _generation++;
    _category = category;
    _teamId = teamId;
    _clearResults();
    notifyListeners();
  }

  void _clearResults() {
    _items.clear();
    _nextCursor = null;
    _total = null;
    _unknownTeam = false;
    _failed = null;
    _loadedPages = 0;
    _lastRead = null;
  }

  Future<void> refresh({bool Function()? isVisible}) async {
    if (canRefresh && (isVisible?.call() ?? true)) {
      await _read(WorkRead.firstPage, isVisible: isVisible);
    }
  }

  Future<void> loadMore() async {
    if (canRefresh && hasMore && _failed != WorkRead.firstPage) {
      await _read(WorkRead.nextPage);
    }
  }

  Future<void> _read(WorkRead mode, {bool Function()? isVisible}) async {
    final generation = _generation;
    _pending = mode;
    notifyListeners();
    try {
      var page = await _client.workItems(
        _origin,
        category: _category,
        teamId: _teamId,
        cursor: mode == WorkRead.firstPage ? null : _nextCursor,
      );
      if (generation != _generation) return;
      if (mode == WorkRead.firstPage) {
        // Cursors are opaque and can change between snapshots. Reconcile
        // the loaded window along the new chain, publishing it atomically.
        // A failed or interrupted later page leaves the old window intact.
        List<WorkItem>? earlier;
        var pages = 1;
        while (pages < _loadedPages && page.nextCursor != null) {
          if (!(isVisible?.call() ?? true)) return;
          (earlier ??= []).addAll(page.items);
          page = await _client.workItems(
            _origin,
            category: _category,
            teamId: _teamId,
            cursor: page.nextCursor,
          );
          if (generation != _generation) return;
          pages++;
        }
        _items.clear();
        if (earlier != null) _items.addAll(earlier);
        _loadedPages = pages;
      } else {
        _loadedPages++;
      }
      _items.addAll(page.items);
      _total = page.total;
      _nextCursor = page.nextCursor;
      _lastRead = _client.now();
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
      if (!_disposed) {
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
