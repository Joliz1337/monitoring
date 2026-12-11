"""IPSet blocklist management router"""

import ipaddress
import re
from collections.abc import Iterable

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field, field_validator
from typing import Optional

from app.services.dest_ban import EnforcerStatus, get_dest_ban
from app.services.haproxy_dest_ban_config import normalize_destination
from app.services.ipset_manager import get_ipset_manager, normalize_port_specs

router = APIRouter(prefix="/api/ipset", tags=["ipset"])

MAX_DEST_BAN_DESTINATIONS = 20000
MAX_REPORTED_INVALID = 10
# Нестрого: имя сервера панель берёт из его URL как есть, а отказ из-за одного имени снимал бы
# запрет со всех релеев сразу. Адреса списка только сравниваются и никуда не подставляются
_HOSTNAME = re.compile(r"[A-Za-z0-9._-]{1,253}")


def _destination(raw: str) -> str:
    """Адрес сервера в виде, в котором нода сравнивает его с адресами строк server."""
    host = normalize_destination(raw)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if not _HOSTNAME.fullmatch(host):
            raise ValueError(f"Invalid destination: {raw!r}")
    return host


class IpAddRequest(BaseModel):
    ip: str = Field(..., description="IP address or CIDR notation")
    permanent: bool = Field(True, description="Add to permanent list (True) or temp list (False)")
    direction: str = Field("in", pattern="^(in|out)$", description="Traffic direction: in or out")


class IpRemoveRequest(BaseModel):
    ip: str = Field(..., description="IP address or CIDR notation")
    permanent: bool = Field(True, description="Remove from permanent list (True) or temp list (False)")
    direction: str = Field("in", pattern="^(in|out)$", description="Traffic direction: in or out")


class BulkIpRequest(BaseModel):
    ips: list[str] = Field(..., description="List of IP addresses or CIDR notations")
    permanent: bool = Field(True, description="Target permanent list (True) or temp list (False)")
    direction: str = Field("in", pattern="^(in|out)$", description="Traffic direction: in or out")
    timeout: Optional[int] = Field(None, ge=1, le=2592000, description="Per-request timeout in seconds (overrides default for temp list)")


class PortBanRequest(BaseModel):
    ips: list[str] = Field(..., min_length=1, description="IP addresses or CIDR notations")
    ports: list[str] = Field(..., min_length=1, description="Ports or ranges: 8443, 10000-10100")
    timeout: int = Field(..., ge=1, le=2592000, description="Ban duration in seconds")

    @field_validator("ports")
    @classmethod
    def _normalize_ports(cls, value: list[str]) -> list[str]:
        return normalize_port_specs(value)


class DestBanRequest(BaseModel):
    ips: list[str] = Field(default_factory=list, description="Caught client IPs or CIDR; empty — only the destination list is synced")
    destinations: list[str] = Field(
        ..., max_length=MAX_DEST_BAN_DESTINATIONS,
        description="Full list of addresses of servers closed to caught clients; empty switches the ban off",
    )
    timeout: int = Field(..., ge=1, le=2592000, description="Ban duration in seconds")

    @field_validator("destinations")
    @classmethod
    def _normalize_destinations(cls, value: list[str]) -> list[str]:
        return list(dict.fromkeys(_destination(item) for item in value))


class UnbanRequest(BaseModel):
    ips: list[str] = Field(..., min_length=1, description="IP addresses or CIDR notations")


class SyncRequest(BaseModel):
    ips: list[str] = Field(..., description="List of IP addresses or CIDR notations")
    permanent: bool = Field(True, description="Target permanent list (True) or temp list (False)")
    direction: str = Field("in", pattern="^(in|out)$", description="Traffic direction: in or out")


class AllowSyncRequest(BaseModel):
    ips: list[str] = Field(..., description="List of IP addresses or CIDR notations")
    direction: str = Field("in", pattern="^(in|out)$", description="Traffic direction: in or out")


class PingBlockRequest(BaseModel):
    enabled: bool = Field(..., description="Drop incoming ping from everyone except the allowlist")


class TimeoutRequest(BaseModel):
    timeout: int = Field(..., ge=1, le=2592000, description="Timeout in seconds (1-2592000)")


@router.get("/status")
def get_status():
    """Get ipset lists status for both directions"""
    manager = get_ipset_manager()
    status = manager.get_status()
    return {
        "incoming": {
            "permanent_count": status.incoming.permanent_count,
            "temp_count": status.incoming.temp_count,
            "iptables_rules_exist": status.incoming.iptables_rules_exist,
            "allow_count": status.incoming.allow_count,
        },
        "outgoing": {
            "permanent_count": status.outgoing.permanent_count,
            "temp_count": status.outgoing.temp_count,
            "iptables_rules_exist": status.outgoing.iptables_rules_exist,
            "allow_count": status.outgoing.allow_count,
        },
        "temp_timeout": status.temp_timeout,
        "ping_blocked": status.ping_blocked,
        # Backward compat fields (incoming totals)
        "permanent_count": status.incoming.permanent_count,
        "temp_count": status.incoming.temp_count,
        "iptables_rules_exist": status.incoming.iptables_rules_exist,
    }


@router.get("/list/{set_type}")
def list_ips(set_type: str, direction: str = "in"):
    """Get IPs from list

    Args:
        set_type: 'permanent' or 'temp'
        direction: 'in' or 'out'
    """
    if set_type not in ('permanent', 'temp'):
        raise HTTPException(status_code=400, detail="set_type must be 'permanent' or 'temp'")
    if direction not in ('in', 'out'):
        raise HTTPException(status_code=400, detail="direction must be 'in' or 'out'")
    
    manager = get_ipset_manager()
    ips = manager.list_ips(permanent=(set_type == 'permanent'), direction=direction)
    
    return {
        "set_type": set_type,
        "direction": direction,
        "count": len(ips),
        "ips": ips
    }


@router.post("/add")
def add_ip(request: IpAddRequest):
    """Add IP/CIDR to blocklist"""
    manager = get_ipset_manager()
    success, message = manager.add_ip(request.ip, permanent=request.permanent, direction=request.direction)
    
    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return {
        "success": True,
        "message": message,
        "ip": request.ip,
        "list": "permanent" if request.permanent else "temp",
        "direction": request.direction
    }


@router.post("/bulk-add")
def bulk_add_ips(request: BulkIpRequest):
    """Add multiple IPs to blocklist"""
    manager = get_ipset_manager()
    success_count, fail_count, errors = manager.bulk_add(
        request.ips, permanent=request.permanent, direction=request.direction,
        timeout=request.timeout,
    )
    
    return {
        "success": fail_count == 0,
        "total": len(request.ips),
        "added": success_count,
        "failed": fail_count,
        "errors": errors[:10],
        "list": "permanent" if request.permanent else "temp",
        "direction": request.direction
    }


@router.post("/port-ban")
def port_ban(request: PortBanRequest):
    """Temporarily ban IPs on the given ports only (TCP and UDP)."""
    manager = get_ipset_manager()
    success_count, fail_count, errors = manager.port_ban(request.ips, request.ports, request.timeout)

    return {
        "success": fail_count == 0,
        "total": len(request.ips),
        "added": success_count,
        "failed": fail_count,
        "errors": errors[:10],
        "ports": request.ports,
    }


def _enforcers(statuses: Iterable[EnforcerStatus]) -> list[dict]:
    return [
        {"name": status.name, "active": status.active, "reason": status.reason, "rules": status.rules}
        for status in statuses
    ]


@router.post("/dest-ban")
def dest_ban(request: DestBanRequest):
    """Keep caught clients away from the servers with the listed addresses; the list replaces the previous one."""
    report = get_dest_ban().ban(request.ips, request.destinations, request.timeout)
    return {
        "success": True,
        "added": report.added,
        "skipped_allowlisted": report.skipped_allowlisted,
        "invalid": list(report.invalid[:MAX_REPORTED_INVALID]),
        "total_clients": report.total_clients,
        "destinations": report.destinations,
        "closed_connections": report.closed_connections,
        "enforcers": _enforcers(report.enforcers),
    }


@router.get("/dest-ban")
def dest_ban_state():
    """Destination ban state without changing it."""
    report = get_dest_ban().report()
    return {
        "total_clients": report.total_clients,
        "destinations": report.destinations,
        "enforcers": _enforcers(report.enforcers),
    }


@router.post("/unban")
def unban(request: UnbanRequest):
    """Lift temporary bans early: the whole-IP ban, the per-port ban and the destination ban."""
    manager = get_ipset_manager()
    addresses, invalid, _ = manager.prepare_block_ips(request.ips)
    success, message = manager.lift_temp_bans(addresses)
    if not success:
        raise HTTPException(status_code=500, detail=message)

    return {
        "success": True,
        "message": message,
        "invalid": invalid[:MAX_REPORTED_INVALID],
        "dest_ban_released": get_dest_ban().release(addresses),
    }


@router.delete("/remove")
def remove_ip(request: IpRemoveRequest):
    """Remove IP/CIDR from blocklist"""
    manager = get_ipset_manager()
    success, message = manager.remove_ip(request.ip, permanent=request.permanent, direction=request.direction)
    
    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return {
        "success": True,
        "message": message,
        "ip": request.ip,
        "list": "permanent" if request.permanent else "temp",
        "direction": request.direction
    }


@router.post("/bulk-remove")
def bulk_remove_ips(request: BulkIpRequest):
    """Remove multiple IPs from blocklist"""
    manager = get_ipset_manager()
    success_count, fail_count, errors = manager.bulk_remove(
        request.ips, permanent=request.permanent, direction=request.direction
    )
    
    return {
        "success": fail_count == 0,
        "total": len(request.ips),
        "removed": success_count,
        "failed": fail_count,
        "errors": errors[:10],
        "list": "permanent" if request.permanent else "temp",
        "direction": request.direction
    }


@router.post("/clear/{set_type}")
def clear_set(set_type: str, direction: str = "in"):
    """Clear all IPs from list

    Args:
        set_type: 'permanent' or 'temp'
        direction: 'in' or 'out'
    """
    if set_type not in ('permanent', 'temp'):
        raise HTTPException(status_code=400, detail="set_type must be 'permanent' or 'temp'")
    if direction not in ('in', 'out'):
        raise HTTPException(status_code=400, detail="direction must be 'in' or 'out'")
    
    manager = get_ipset_manager()
    success, message = manager.clear_set(permanent=(set_type == 'permanent'), direction=direction)
    
    if not success:
        raise HTTPException(status_code=500, detail=message)
    
    return {
        "success": True,
        "message": message,
        "set_type": set_type,
        "direction": direction
    }


@router.put("/timeout")
def set_timeout(request: TimeoutRequest):
    """Change temp list timeout (recreates both direction temp lists)"""
    manager = get_ipset_manager()
    success, message = manager.set_timeout(request.timeout)
    
    if not success:
        raise HTTPException(status_code=500, detail=message)
    
    return {
        "success": True,
        "message": message,
        "timeout": request.timeout
    }


@router.post("/sync")
def sync_list(request: SyncRequest):
    """Sync (replace) entire list with new IPs — atomic diff-based."""
    manager = get_ipset_manager()
    success, message, result = manager.sync(
        request.ips, permanent=request.permanent, direction=request.direction
    )

    if not success:
        raise HTTPException(status_code=500, detail=message)

    return {
        "success": True,
        "message": message,
        "list": "permanent" if request.permanent else "temp",
        "direction": request.direction,
        "total": result['total'],
        "added": result['added'],
        "removed": result['removed'],
        "invalid": result['invalid'][:10] if result['invalid'] else [],
        "skipped_non_public": result.get('skipped_non_public', 0)
    }


@router.post("/allowlist/sync")
def sync_allowlist(request: AllowSyncRequest):
    """Sync (replace) entire allow list — trusted IPs that always pass (ACCEPT)."""
    manager = get_ipset_manager()
    success, message, result = manager.sync_allow(request.ips, direction=request.direction)

    if not success:
        raise HTTPException(status_code=500, detail=message)

    return {
        "success": True,
        "message": message,
        "list": "allow",
        "direction": request.direction,
        "total": result['total'],
        "added": result['added'],
        "removed": result['removed'],
        "invalid": result['invalid'][:10] if result['invalid'] else []
    }


@router.post("/ping-block")
def set_ping_block(request: PingBlockRequest):
    """Close incoming ping (ICMP echo-request) for everyone except the allowlist."""
    manager = get_ipset_manager()
    success, message = manager.set_ping_block(request.enabled)

    if not success:
        raise HTTPException(status_code=500, detail=message)

    return {"success": True, "message": message, "enabled": request.enabled}
