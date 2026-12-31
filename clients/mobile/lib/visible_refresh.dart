import 'dart:async';

import 'package:flutter/widgets.dart';

/// A nested navigator's top route remains current in an offstage tab. Notify
/// schedulers when their tab is covered, and check live state between pages.
class ReadBranch extends InheritedWidget {
  const ReadBranch({
    super.key,
    required this.active,
    required this.isCurrent,
    required super.child,
  });

  final bool active;
  final bool Function() isCurrent;

  @override
  bool updateShouldNotify(ReadBranch oldWidget) => active != oldWidget.active;
}

/// Reads on the first current, foreground frame, then 30 seconds after each
/// completion or at the factory's retry deadline if rate limited. A covered
/// route keeps its freshness.
/// Give the widget a new key when its underlying resource changes.
class VisibleRefresh extends StatefulWidget {
  const VisibleRefresh({
    super.key,
    required this.onRefresh,
    required this.enabled,
    required this.child,
    this.scope,
    this.retryIn,
    this.now,
    this.interrupted,
    this.onAsked,
  });

  final Future<void> Function() onRefresh;

  /// Whether this resource may be read (false after e.g. 401 or removal).
  /// Do not toggle this for a pending read; the scheduler owns that state.
  final bool enabled;
  final Widget child;

  /// Equal scopes serialize reads even when an old route is being replaced.
  final Object? scope;
  final Duration Function()? retryIn;
  final DateTime Function()? now;

  /// An unfinished cursor chain isn't a fresh observation. Resume it when
  /// visible rather than leaving an unobserved list blank for an interval.
  final bool Function()? interrupted;

  /// Called for a manual refresh that may read, before its read. An automatic
  /// refresh and a refused one do not call it.
  final VoidCallback? onAsked;

  /// Subscribe a route's read controls to both navigator layers.
  static bool isCurrentOf(BuildContext context) {
    final branch = context.dependOnInheritedWidgetOfExactType<ReadBranch>();
    return (ModalRoute.isCurrentOf(context) ?? true) &&
        (branch?.active ?? true);
  }

  static bool isVisible(BuildContext context) {
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    final branch = context.getInheritedWidgetOfExactType<ReadBranch>();
    return (lifecycle == null || lifecycle == AppLifecycleState.resumed) &&
        (branch == null || branch.isCurrent()) &&
        (ModalRoute.of(context)?.isCurrent ?? true);
  }

  /// Consult the same origin-wide gate at menu opening time, even if another
  /// tab started a read or received a 429 while this one was offstage.
  static bool canStartManual(BuildContext context) {
    final state = context.findAncestorStateOfType<_VisibleRefreshState>()!;
    return state._eligible &&
        state._flight == null &&
        !_VisibleRefreshState._occupied.containsKey(state.widget.scope) &&
        (state.widget.retryIn?.call() ?? Duration.zero) <= Duration.zero;
  }

  /// Refresh from a descendant, or run a manual-only action such as load more.
  /// An in-flight read is joined. Manual reads still obey the client's gate.
  static Future<void> manual(
    BuildContext context, {
    Future<void> Function()? onRefresh,
  }) {
    final state = context.findAncestorStateOfType<_VisibleRefreshState>()!;
    return state._start(manual: onRefresh ?? state.widget.onRefresh);
  }

  @override
  State<VisibleRefresh> createState() => _VisibleRefreshState();
}

class _VisibleRefreshState extends State<VisibleRefresh>
    with WidgetsBindingObserver {
  static const _interval = Duration(seconds: 30);
  static final _occupied = <Object, Future<void>>{};

  Timer? _timer;
  DateTime? _nextRead;
  Future<void>? _flight;
  Future<void> Function()? _manual;
  bool _frameQueued = false;
  bool _current = false;

  bool get _eligible {
    // Some embedders provide no initial lifecycle message. In that case the
    // first current frame is visible; every explicit non-resumed state pauses.
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    return mounted &&
        widget.enabled &&
        _current &&
        (lifecycle == null || lifecycle == AppLifecycleState.resumed);
  }

  DateTime _now() => (widget.now ?? DateTime.now)();

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeDependencies() {
    super.didChangeDependencies();
    final current = VisibleRefresh.isCurrentOf(context);
    if (current != _current) {
      _current = current;
      _reschedule();
    }
  }

  @override
  void didUpdateWidget(VisibleRefresh oldWidget) {
    super.didUpdateWidget(oldWidget);
    if (widget.enabled != oldWidget.enabled) _reschedule();
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) => _reschedule();

  Duration _remaining() {
    final next = _nextRead;
    // Let the first read see the client's local rate-limit error, rather than
    // leaving a newly opened route showing a spinner throughout a cooldown.
    if (next == null) return Duration.zero;
    final freshness = next.difference(_now());
    final cooldown = widget.retryIn?.call() ?? Duration.zero;
    return cooldown > freshness ? cooldown : freshness;
  }

  void _reschedule() {
    _timer?.cancel();
    _timer = null;
    if (!_eligible || _flight != null) return;
    final remaining = _remaining();
    if (remaining > Duration.zero) {
      _timer = Timer(remaining, _queueFrame);
    } else {
      _queueFrame();
    }
  }

  // Route changes (including popup routes) take effect in the next build.
  // Wait for that frame instead of reading against an outdated route.
  void _queueFrame() {
    if (_frameQueued || !_eligible) return;
    _frameQueued = true;
    final binding = WidgetsBinding.instance;
    binding.addPostFrameCallback((_) {
      _frameQueued = false;
      if (_eligible) unawaited(_start());
    });
    binding.ensureVisualUpdate();
  }

  Future<void> _start({Future<void> Function()? manual}) {
    if (!_eligible) return Future<void>.value();
    _timer?.cancel();
    if (manual != null) {
      _manual = manual;
      if ((widget.retryIn?.call() ?? Duration.zero) <= Duration.zero) {
        widget.onAsked?.call();
      }
    }
    final scope = widget.scope;
    return _flight ??= Future<void>.microtask(() => _run(scope)).whenComplete(
      () {
        _manual = null;
        _flight = null;
        _reschedule();
      },
    );
  }

  Future<void> _run(Object? scope) async {
    while (_eligible && scope != null && widget.scope == scope) {
      final occupied = _occupied[scope];
      if (occupied == null) break;
      await occupied;
    }
    // A push/pop can precede this route's next dependency notification.
    if (!_eligible ||
        widget.scope != scope ||
        !VisibleRefresh.isVisible(context))
      return;
    final manual = _manual;
    if (manual == null && _remaining() > Duration.zero) return;

    Completer<void>? release;
    if (scope != null) {
      release = Completer<void>();
      _occupied[scope] = release.future;
    }
    try {
      await (manual ?? widget.onRefresh)();
    } finally {
      if (release != null) {
        _occupied.remove(scope);
        release.complete();
      }
      if (mounted) {
        final now = _now();
        final cooldown = widget.retryIn?.call() ?? Duration.zero;
        // During backoff the client owns the deadline. A manual pull blocked
        // by the same gate must not add another 30s to that deadline.
        final incomplete = widget.interrupted?.call() ?? false;
        _nextRead = cooldown > Duration.zero || incomplete
            ? now
            : now.add(_interval);
      }
    }
  }

  @override
  void dispose() {
    WidgetsBinding.instance.removeObserver(this);
    _timer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) => widget.child;
}
