"""Connector service registry.

Each connector addon registers its service class at import time::

    @register('shopify')
    class ShopifyService(ConnectorService):
        ...

A registered class is only used when the matching ``ict.connector`` record
exists in the database, i.e. when the connector addon is installed there.
"""
_SERVICES = {}


def register(technical_key):
    def decorator(cls):
        cls.technical_key = technical_key
        _SERVICES[technical_key] = cls
        return cls
    return decorator


def get_service_class(technical_key):
    return _SERVICES.get(technical_key)
