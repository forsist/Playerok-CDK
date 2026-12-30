import asyncio

if __name__ == "__main__":
    from core.updater import apply_pending
    apply_pending()
    from cdx_runtime import main
    asyncio.run(main())
