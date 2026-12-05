import 'dart:async';

import 'package:flutter/material.dart';

import 'factory_client.dart';
import 'navigation_controls.dart';
import 'visible_refresh.dart';

String localStamp(DateTime time) =>
    time.toLocal().toIso8601String().split('.').first.replaceFirst('T', ' ');

class ReadRefreshIndicator extends StatelessWidget {
  const ReadRefreshIndicator({
    super.key,
    required this.enabled,
    required this.onRefresh,
    required this.label,
    required this.child,
  });

  final bool enabled;
  final RefreshCallback onRefresh;
  final String label;
  final Widget child;

  bool _accept(ScrollNotification n) =>
      enabled && defaultScrollNotificationPredicate(n);

  @override
  Widget build(BuildContext context) => MediaQuery.disableAnimationsOf(context)
      ? RefreshIndicator.noSpinner(
          onRefresh: onRefresh,
          semanticsLabel: label,
          notificationPredicate: _accept,
          child: child,
        )
      : RefreshIndicator(
          onRefresh: onRefresh,
          semanticsLabel: label,
          notificationPredicate: _accept,
          child: child,
        );
}

class ReadScaffold extends StatefulWidget {
  const ReadScaffold({
    super.key,
    required this.title,
    required this.refreshTooltip,
    required this.refreshKey,
    required this.client,
    required this.origin,
    required this.canRead,
    required this.body,
  });

  final String title;
  final String refreshTooltip;
  final String refreshKey;
  final FactoryClient client;
  final Uri origin;
  final bool canRead;
  final Widget Function(BuildContext, VoidCallback?, String?) body;

  @override
  State<ReadScaffold> createState() => _ReadScaffoldState();
}

class _ReadScaffoldState extends State<ReadScaffold> {
  Timer? retryTimer;

  @override
  void dispose() {
    retryTimer?.cancel();
    super.dispose();
  }

  @override
  Widget build(BuildContext context) {
    final current = VisibleRefresh.isCurrentOf(context);
    final remaining = widget.client.retryIn(widget.origin);
    final limited = remaining > Duration.zero;
    if (current && limited) {
      // Re-enable manual actions at expiry; only VisibleRefresh schedules reads.
      retryTimer ??= Timer(remaining, () => setState(() => retryTimer = null));
    }
    final canRefresh = current && widget.canRead && !limited;
    Future<void> refresh() => VisibleRefresh.manual(context);
    final rateLimit = limited
        ? 'Rate limited. Try again at ${localStamp(widget.client.now().add(remaining))}.'
        : null;
    return Scaffold(
      resizeToAvoidBottomInset: false,
      appBar: AppBar(
        leading: ShellActions.leading(context),
        title: Text(widget.title),
        actions: [
          ReadOverflow(refreshKey: widget.refreshKey, canRefresh: canRefresh),
        ],
      ),
      body: SafeArea(
        child: Align(
          alignment: Alignment.topCenter,
          child: ConstrainedBox(
            constraints: const BoxConstraints(maxWidth: 640),
            child: ReadRefreshIndicator(
              onRefresh: refresh,
              label: widget.refreshTooltip,
              enabled: canRefresh,
              child: widget.body(
                context,
                canRefresh ? refresh : null,
                rateLimit,
              ),
            ),
          ),
        ),
      ),
    );
  }
}
