import 'package:flutter/material.dart';

import 'visible_refresh.dart';

/// Controller and About actions shared by the shell's nested navigators.
class ShellActions extends InheritedWidget {
  const ShellActions({
    super.key,
    required this.changeController,
    required this.about,
    required super.child,
  });

  final VoidCallback changeController, about;

  static ShellActions? of(BuildContext context) =>
      context.dependOnInheritedWidgetOfExactType<ShellActions>();

  @override
  bool updateShouldNotify(ShellActions oldWidget) =>
      oldWidget.changeController != changeController ||
      oldWidget.about != about;
}

Route<T> mobileRoute<T>(BuildContext context, WidgetBuilder builder) {
  if (!MediaQuery.disableAnimationsOf(context)) {
    return MaterialPageRoute<T>(builder: builder);
  }
  return PageRouteBuilder<T>(
    transitionDuration: Duration.zero,
    reverseTransitionDuration: Duration.zero,
    pageBuilder: (context, _, _) => builder(context),
  );
}

enum _Action { refresh, controller, about }

class ReadOverflow extends StatelessWidget {
  const ReadOverflow({
    super.key,
    required this.refreshKey,
    required this.canRefresh,
    this.promoteRefresh = false,
  });

  final String refreshKey;
  final bool canRefresh;
  final bool promoteRefresh;

  @override
  Widget build(BuildContext context) {
    final shell = ShellActions.of(context);
    // Reserve room for the square mark, overflow and padding, then budget
    // scalable space for two identity lines and the visible Refresh label.
    final direct =
        promoteRefresh &&
        MediaQuery.sizeOf(context).width -
                MediaQuery.paddingOf(context).horizontal >=
            128 + 15 * MediaQuery.textScalerOf(context).scale(16);
    final menu = PopupMenuButton<_Action>(
      tooltip: 'More options',
      style: IconButton.styleFrom(minimumSize: const Size.square(48)),
      useRootNavigator: true,
      constraints: const BoxConstraints(minWidth: 196, maxWidth: 340),
      popUpAnimationStyle: MediaQuery.disableAnimationsOf(context)
          ? AnimationStyle.noAnimation
          : null,
      itemBuilder: (_) => [
        if (!direct)
          PopupMenuItem(
            key: ValueKey(refreshKey),
            enabled: canRefresh && VisibleRefresh.canStartManual(context),
            value: _Action.refresh,
            child: const Text('Refresh'),
          ),
        if (shell != null) ...[
          const PopupMenuItem(
            value: _Action.controller,
            child: Text('Change controller'),
          ),
          const PopupMenuItem(value: _Action.about, child: Text('About')),
        ],
      ],
      onSelected: (action) {
        switch (action) {
          case _Action.refresh:
            // isCurrent notifications follow the popup's pop on the next
            // frame. A due poll on that frame joins this same flight.
            WidgetsBinding.instance.addPostFrameCallback((_) {
              if (context.mounted) VisibleRefresh.manual(context);
            });
            WidgetsBinding.instance.ensureVisualUpdate();
          case _Action.controller:
            shell!.changeController();
          case _Action.about:
            shell!.about();
        }
      },
    );
    if (!direct) return menu;
    return Row(
      mainAxisSize: MainAxisSize.min,
      children: [
        TextButton.icon(
          key: ValueKey(refreshKey),
          style: TextButton.styleFrom(
            minimumSize: const Size(48, 48),
            foregroundColor: Theme.of(context).colorScheme.primary,
          ),
          onPressed: canRefresh ? () => VisibleRefresh.manual(context) : null,
          icon: const Icon(Icons.refresh),
          label: const Text('Refresh'),
        ),
        menu,
      ],
    );
  }
}
