import 'package:flutter/material.dart';

import 'visible_refresh.dart';

/// The tab's root can return to Overview; deeper routes keep their normal Back.
class ShellActions extends InheritedWidget {
  const ShellActions({
    super.key,
    required this.changeController,
    required this.about,
    required this.overview,
    required super.child,
  });

  final VoidCallback changeController, about, overview;

  static ShellActions? of(BuildContext context) =>
      context.dependOnInheritedWidgetOfExactType<ShellActions>();

  static Widget? leading(BuildContext context) {
    final shell = of(context);
    if (shell == null || ModalRoute.of(context)?.isFirst != true) return null;
    return BackButton(onPressed: shell.overview);
  }

  @override
  bool updateShouldNotify(ShellActions oldWidget) =>
      oldWidget.changeController != changeController ||
      oldWidget.about != about ||
      oldWidget.overview != overview;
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
  });

  final String refreshKey;
  final bool canRefresh;

  @override
  Widget build(BuildContext context) {
    final shell = ShellActions.of(context);
    return PopupMenuButton<_Action>(
      tooltip: 'More options',
      style: IconButton.styleFrom(minimumSize: const Size.square(48)),
      useRootNavigator: true,
      constraints: const BoxConstraints(minWidth: 196, maxWidth: 340),
      popUpAnimationStyle: MediaQuery.disableAnimationsOf(context)
          ? AnimationStyle.noAnimation
          : null,
      itemBuilder: (_) => [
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
  }
}
