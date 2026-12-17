from abc import ABC, abstractmethod


class TransportError(Exception):
    """Transport or protocol framing failure."""


class TransportTimeout(TransportError):
    """An entire response was not received within the deadline."""


class Transport(ABC):
    @abstractmethod
    def connect(self) -> None:
        ...

    @abstractmethod
    def close(self) -> None:
        ...

    @abstractmethod
    def write(self, command: str) -> None:
        ...

    @abstractmethod
    def query(self, command: str) -> str:
        ...
