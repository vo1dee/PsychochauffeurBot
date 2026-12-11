"""
Service Registry and Dependency Injection Container

Provides centralized singleton service management and lifecycle coordination
for the PsychoChauffeur bot application.
"""

import asyncio
import inspect
import logging
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

T = TypeVar("T")

logger = logging.getLogger(__name__)


class ServiceInterface(ABC):
    """Base interface for all services."""

    @abstractmethod
    async def initialize(self) -> None:
        """Initialize the service."""
        pass

    @abstractmethod
    async def shutdown(self) -> None:
        """Shutdown the service."""
        pass


@dataclass
class ServiceDescriptor:
    """Describes how a singleton service should be created and managed."""

    service_type: type[Any]
    implementation: type[Any] | Callable[..., Any]
    dependencies: list[str] | None = None
    factory: Callable[..., Any] | None = None
    manage_lifecycle: bool = True

    def __post_init__(self) -> None:
        if self.dependencies is None:
            self.dependencies = []


class ServiceRegistry:
    """Central service registry for dependency injection and lifecycle management."""

    def __init__(self) -> None:
        self._services: dict[str, ServiceDescriptor] = {}
        self._instances: dict[str, Any] = {}
        self._initialization_order: list[str] = []
        self._initialized_services: set[str] = set()

    def register_instance(
        self,
        name: str,
        instance: Any,
        *,
        manage_lifecycle: bool = True,
    ) -> "ServiceRegistry":
        """Register an existing instance, optionally outside registry lifecycle management."""
        self._instances[name] = instance
        self._services[name] = ServiceDescriptor(
            service_type=type(instance),
            implementation=type(instance),
            manage_lifecycle=manage_lifecycle,
        )
        return self

    def register_singleton(
        self,
        name: str,
        service_type: type[T],
        implementation: type[T] | Callable[[], T] | None = None,
        dependencies: list[str] | None = None,
    ) -> "ServiceRegistry":
        """Register a singleton service that will be created once and reused."""
        self._services[name] = ServiceDescriptor(
            service_type=service_type,
            implementation=implementation if implementation is not None else service_type,
            dependencies=dependencies or [],
        )
        return self

    def register_factory(
        self,
        name: str,
        service_type: type[T],
        factory: Callable[..., T],
        dependencies: list[str] | None = None,
    ) -> "ServiceRegistry":
        """Register a singleton service created via a custom factory function."""
        self._services[name] = ServiceDescriptor(
            service_type=service_type,
            implementation=factory,
            dependencies=dependencies or [],
            factory=factory,
        )
        return self

    def get_service(self, name: str) -> Any:
        """Get a service instance by name."""
        if name not in self._services:
            raise ValueError(f"Service '{name}' is not registered")

        if name not in self._instances:
            descriptor = self._services[name]
            self._instances[name] = self._create_service_instance(name, descriptor)
        return self._instances[name]

    def _create_service_instance(self, name: str, descriptor: ServiceDescriptor) -> Any:
        """Create a new service instance, resolving declared dependencies first."""
        try:
            dependencies = {dep_name: self.get_service(dep_name) for dep_name in (descriptor.dependencies or [])}

            if descriptor.factory:
                if dependencies:
                    return descriptor.factory(self, **dependencies)
                return descriptor.factory(self)

            if dependencies:
                return descriptor.implementation(**dependencies)
            return descriptor.implementation()
        except Exception as e:
            logger.error(f"Failed to create service '{name}': {e}")
            raise

    async def initialize_services(self) -> None:
        """Initialize all registered services in dependency order."""
        self._calculate_initialization_order()

        for service_name in self._initialization_order:
            if service_name not in self._initialized_services:
                await self._initialize_service(service_name)

    def _calculate_initialization_order(self) -> None:
        """Topologically sort services based on declared dependencies."""
        visited: set[str] = set()
        temp_visited: set[str] = set()
        order: list[str] = []

        def visit(service_name: str) -> None:
            if service_name in temp_visited:
                raise ValueError(f"Circular dependency detected involving service '{service_name}'")
            if service_name in visited:
                return

            temp_visited.add(service_name)
            descriptor = self._services.get(service_name)
            if descriptor and descriptor.dependencies:
                for dep in descriptor.dependencies:
                    visit(dep)

            temp_visited.remove(service_name)
            visited.add(service_name)
            if descriptor is None or descriptor.manage_lifecycle:
                order.append(service_name)

        for service_name in self._services:
            visit(service_name)

        self._initialization_order = order

    async def _initialize_service(self, service_name: str) -> None:
        """Initialize a specific service if it defines an initialize method."""
        try:
            service = self.get_service(service_name)
            if hasattr(service, "initialize") and callable(service.initialize):
                if inspect.iscoroutinefunction(service.initialize):
                    await service.initialize()
                else:
                    service.initialize()
            self._initialized_services.add(service_name)
            logger.info(f"Initialized service: {service_name}")
        except Exception as e:
            logger.error(f"Failed to initialize service '{service_name}': {e}")
            raise

    async def shutdown_services(self) -> None:
        """Shutdown all initialized services in reverse initialization order."""
        for service_name in reversed(self._initialization_order):
            if service_name in self._initialized_services:
                await self._shutdown_service(service_name)
        self._initialized_services.clear()

    async def _shutdown_service(self, service_name: str) -> None:
        """Shutdown a specific service if it defines a shutdown method."""
        try:
            service = self._instances.get(service_name)
            if service is None:
                return
            if hasattr(service, "shutdown") and callable(service.shutdown):
                if inspect.iscoroutinefunction(service.shutdown):
                    await asyncio.wait_for(service.shutdown(), timeout=5.0)
                else:
                    service.shutdown()
            logger.info(f"Shutdown service: {service_name}")
        except TimeoutError:
            logger.warning(f"Service '{service_name}' shutdown timed out")
        except Exception as e:
            logger.error(f"Failed to shutdown service '{service_name}': {e}")

    def is_registered(self, name: str) -> bool:
        """Check if a service is registered."""
        return name in self._services

    def get_registered_services(self) -> list[str]:
        """Get list of all registered service names."""
        return list(self._services.keys())

    def clear(self) -> None:
        """Clear all registered services and instances."""
        self._services.clear()
        self._instances.clear()
        self._initialization_order.clear()
        self._initialized_services.clear()
