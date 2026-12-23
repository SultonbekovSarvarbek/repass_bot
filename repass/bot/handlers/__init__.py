from aiogram import Router

from . import admin, alerts, boost, catalog, common, mailing, my, nutrition, offers, pay, prices, safe, sell


def build_router() -> Router:
    root = Router(name="root")
    # Order matters: main-menu buttons work from any step, the fallback goes last.
    # pay goes early: a payment arrives as a message whatever step the seller is on.
    children = (common.menu_router, pay.router, admin.router, prices.router, catalog.router, alerts.router, sell.router,
                my.router, boost.router, safe.router, nutrition.router, mailing.router,
                offers.router,  # after the menus of the others: a menu button pressed while a price is awaited still works
                common.fallback_router)
    for child in children:
        # Routers are module-level; detach them so a dispatcher can be rebuilt in the same process
        # (tests simulate a bot restart this way).
        child._parent_router = None
        root.include_router(child)
    return root
