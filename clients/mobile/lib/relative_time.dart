import 'dart:async';

import 'package:flutter/material.dart';

import 'read_scaffold.dart' show localStamp;
import 'visible_refresh.dart' show VisibleRefresh;

/// The Overview's first observation-age bucket is less than one minute old.
/// A controller timestamp ahead of the device cannot establish freshness.
bool isRecentObservation(Duration age) => !age.isNegative && age.inMinutes == 0;

/// Time until the next visible label change, including recovery from clock skew.
Duration nextAgeChange(Duration age) {
  if (age.isNegative) return -age;
  if (age.inHours == 0) return Duration(minutes: age.inMinutes + 1) - age;
  if (age.inDays == 0) return Duration(hours: age.inHours + 1) - age;
  return Duration(days: age.inDays + 1) - age;
}

String _relativeAge(Duration age) {
  if (age.inMinutes == 0) return 'just now';
  if (age.inHours == 0) return '${age.inMinutes} min ago';
  if (age.inDays == 0) return '${age.inHours} h ago';
  return '${age.inDays} d ago';
}

/// Redraw at the next visible age boundary, without triggering a factory read.
/// A long Retry-After can outlive several labels; a hidden tab needs no timer.
class ReadAgeClock extends StatefulWidget {
  const ReadAgeClock({
    super.key,
    required this.time,
    required this.clock,
    required this.builder,
    this.observedAt,
  });

  final DateTime time;
  final DateTime? observedAt;
  final DateTime Function() clock;
  final Widget Function(BuildContext, DateTime) builder;

  @override
  State<ReadAgeClock> createState() => _ReadAgeClockState();
}

class _ReadAgeClockState extends State<ReadAgeClock>
    with WidgetsBindingObserver {
  Timer? _timer;

  @override
  void initState() {
    super.initState();
    WidgetsBinding.instance.addObserver(this);
  }

  @override
  void didChangeAppLifecycleState(AppLifecycleState state) {
    _timer?.cancel();
    if (state == AppLifecycleState.resumed) setState(() {});
  }

  @override
  Widget build(BuildContext context) {
    final now = widget.clock();
    final current = VisibleRefresh.isCurrentOf(context);
    final lifecycle = WidgetsBinding.instance.lifecycleState;
    _timer?.cancel();
    if (current &&
        (lifecycle == null || lifecycle == AppLifecycleState.resumed)) {
      var delay = nextAgeChange(now.difference(widget.time));
      if (widget.observedAt case final observed?) {
        final next = nextAgeChange(now.difference(observed));
        if (next < delay) delay = next;
      }
      _timer = Timer(delay, () => setState(() {}));
    }
    return widget.builder(context, now);
  }

  @override
  void dispose() {
    _timer?.cancel();
    WidgetsBinding.instance.removeObserver(this);
    super.dispose();
  }
}

class RelativeReadTime extends StatelessWidget {
  const RelativeReadTime({super.key, required this.time, required this.clock});

  final DateTime time;
  final DateTime Function() clock;

  @override
  Widget build(BuildContext context) => ReadAgeClock(
    time: time,
    clock: clock,
    builder: (_, now) => RelativeTimeLabel.read(time: time, now: now),
  );
}

/// Short visible time, with the full device-local timestamp available without
/// sight (TalkBack) or a screen reader (long press).
class RelativeTimeLabel extends StatelessWidget {
  const RelativeTimeLabel.read({
    super.key,
    required this.time,
    required this.now,
  }) : _observation = false;

  const RelativeTimeLabel.observed({
    super.key,
    required this.time,
    required this.now,
  }) : _observation = true;

  final DateTime time;
  final DateTime now;
  final bool _observation;

  @override
  Widget build(BuildContext context) {
    final age = now.difference(time);
    final verb = _observation ? 'Observed' : 'Read';
    final description = _observation
        ? 'Observation time'
        : 'Last successful read';
    final relative = age.isNegative
        ? (_observation ? 'Controller time is ahead' : 'Read time is ahead')
        : '$verb ${_relativeAge(age)}';
    final absolute = '$description: ${localStamp(time)} (local)';
    final theme = Theme.of(context);
    return Semantics(
      container: true,
      label: '$relative. $absolute',
      excludeSemantics: true,
      child: Tooltip(
        message: absolute,
        excludeFromSemantics: true,
        child: ConstrainedBox(
          constraints: const BoxConstraints(minWidth: 48, minHeight: 48),
          child: Align(
            widthFactor: 1,
            heightFactor: 1,
            alignment: AlignmentDirectional.centerStart,
            child: Text(
              relative,
              style: theme.textTheme.bodyMedium!.copyWith(
                color: theme.colorScheme.onSurfaceVariant,
              ),
            ),
          ),
        ),
      ),
    );
  }
}
