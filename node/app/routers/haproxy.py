"""HAProxy management API endpoints"""

import asyncio
import logging
from fastapi import APIRouter, HTTPException

from app.capabilities import exec_denial_response, haproxy_config_runs_code
from app.models.haproxy import (
    AllCertificatesResponse,
    CertificateDeleteResponse,
    CertificateGenerateRequest,
    CertificateGenerateResponseExtended,
    CertificateInfo,
    CertificateRenewResponse,
    CertificateRenewSingleResponse,
    CertificateUploadRequest,
    CertificateUploadResponse,
    ConfigApplyRequest,
    ConfigApplyResponse,
    FirewallActionRequest,
    FirewallActionResponse,
    FirewallAdvancedActionRequest,
    FirewallRule,
    FirewallRulesResponse,
    FirewallStatusResponse,
    HAProxyActionResponse,
    HAProxyCertsResponse,
    HAProxyConfigResponse,
    HAProxyRuleCreate,
    HAProxyRuleResponse,
    HAProxyRulesListResponse,
    HAProxyRuleUpdate,
    HAProxyStatsResponse,
    HAProxyStatusResponse,
    HAProxyValidateResponse,
    QuarantineAppliedRow,
    QuarantineRequest,
    QuarantineReserveRow,
    QuarantineReserveSkipped,
    QuarantineResponse,
    QuarantineSkippedBackend,
    QuarantineTargetResult,
    RuntimeWeightResult,
    RuntimeWeightsRequest,
    RuntimeWeightsResponse,
)
from app.services.haproxy_manager import HAProxyRule, StatsSocketUnavailableError, get_haproxy_manager
from app.services.haproxy_quarantine import get_quarantine
from app.services.haproxy_removed_rows import get_removed_rows
from app.services.haproxy_reserve_rows import parse_reserve_row, reserve_rows
from app.services.haproxy_runtime_weights import SocketPermissionError, WeightItem, get_runtime_weights
from app.models.haproxy import BackendServerModel, BalancerOptionsModel
from app.services.firewall_manager import get_firewall_manager
from app.services.dnat_manager import get_dnat_manager
from app.services.loss_probe import get_loss_probe

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/haproxy", tags=["haproxy"])

# Любая правка конфига — это read-modify-write со снимком для отката. Панель шлёт
# такие запросы пачками (bulk-действия), а методы менеджера уходят в тред-пул,
# поэтому без сериализации параллельные правки затирают друг друга.
_config_lock = asyncio.Lock()


def _rule_to_response(r: HAProxyRule) -> HAProxyRuleResponse:
    servers = [
        BackendServerModel(
            name=s.name, address=s.address, port=s.port, weight=s.weight,
            maxconn=s.maxconn, check=s.check, inter=s.inter, fall=s.fall, rise=s.rise,
            send_proxy=s.send_proxy, send_proxy_v2=s.send_proxy_v2,
            backup=s.backup, slowstart=s.slowstart,
            disabled=s.disabled,
        )
        for s in r.servers
    ] if r.servers else []

    bo = None
    if r.balancer_options:
        o = r.balancer_options
        bo = BalancerOptionsModel(
            algorithm=o.algorithm, algorithm_param=o.algorithm_param,
            hash_type=o.hash_type, health_check_type=o.health_check_type,
            httpchk_method=o.httpchk_method, httpchk_uri=o.httpchk_uri,
            httpchk_expect=o.httpchk_expect,
            sticky_type=o.sticky_type, cookie_name=o.cookie_name,
            cookie_options=o.cookie_options,
            stick_table_type=o.stick_table_type, stick_table_size=o.stick_table_size,
            stick_table_expire=o.stick_table_expire,
            retries=o.retries, redispatch=o.redispatch, allbackups=o.allbackups,
            fullconn=o.fullconn, timeout_queue=o.timeout_queue,
        )

    return HAProxyRuleResponse(
        name=r.name, rule_type=r.rule_type, listen_port=r.listen_port,
        target_ip=r.target_ip, target_port=r.target_port,
        cert_domain=r.cert_domain, target_ssl=r.target_ssl,
        send_proxy=r.send_proxy, accept_proxy=r.accept_proxy,
        is_balancer=r.is_balancer,
        servers=servers, balancer_options=bo,
    )


@router.get("/status", response_model=HAProxyStatusResponse)
async def get_haproxy_status():
    """Get HAProxy service status"""
    manager = get_haproxy_manager()
    return await asyncio.to_thread(manager.get_status)


@router.get("/stats", response_model=HAProxyStatsResponse)
async def get_haproxy_stats():
    """Live stats from the HAProxy stats socket (show stat) plus loss per server, read-only"""
    manager = get_haproxy_manager()
    # Менеджер отдаёт свой кэш словарём: модель — свежая копия, разметка его не трогает
    stats = HAProxyStatsResponse.model_validate(await asyncio.to_thread(manager.get_stats))
    quarantined = get_quarantine().quarantined_rows()
    rows = [(proxy.name, server.name) for proxy in stats.proxies for server in proxy.servers]
    reserve = await asyncio.to_thread(reserve_rows, rows, manager.get_config)
    for proxy in stats.proxies:
        for server in proxy.servers:
            server.quarantined = (proxy.name, server.name) in quarantined
            server.reserve_exit = parse_reserve_row(server.name)[1] if (proxy.name, server.name) in reserve else None
    return get_loss_probe().annotate_haproxy(stats)


@router.put("/runtime/weights", response_model=RuntimeWeightsResponse)
async def set_runtime_weights(request: RuntimeWeightsRequest):
    """Веса серверов по нагрузке от панели: на лету, без reload, с ограниченным сроком"""
    items = [WeightItem(w.backend, w.server, w.weight) for w in request.weights]
    try:
        result = await asyncio.to_thread(get_runtime_weights().apply, items, request.ttl_seconds)
    except StatsSocketUnavailableError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except SocketPermissionError:
        raise HTTPException(status_code=409, detail="HAProxy stats socket is not admin level")
    return RuntimeWeightsResponse(
        results=[RuntimeWeightResult(backend=r.backend, server=r.server, ok=r.ok, error=r.error) for r in result.results],
        guarded_backends=result.guarded_backends,
    )


@router.put("/runtime/quarantine", response_model=QuarantineResponse)
async def set_quarantine(request: QuarantineRequest):
    """Адреса, выведенные панелью из балансировки: полный список релея, на лету, с ограниченным сроком"""
    targets = [(target.ip, target.port) for target in request.targets]
    dead = frozenset((target.ip, target.port) for target in request.targets if target.dead)
    exits = {(target.ip, target.port): target.exit for target in request.targets if target.exit}
    try:
        results = await asyncio.to_thread(
            get_quarantine().apply, targets, request.ttl_seconds, request.max_share_pct, request.drop_sessions, dead,
            exits,
        )
    except SocketPermissionError:
        raise HTTPException(status_code=409, detail="HAProxy stats socket is not admin level")
    except OSError as e:
        # Сокет не ответил — это не «адреса нет»: панель не должна закрыть запись по такому ответу
        raise HTTPException(status_code=503, detail=str(e) or "HAProxy stats socket is unavailable")
    return QuarantineResponse(results=[
        QuarantineTargetResult(
            ip=result.ip, port=result.port, found=result.found,
            applied=[QuarantineAppliedRow(backend=row.backend, server=row.server, sessions=row.sessions)
                     for row in result.applied],
            skipped=[QuarantineSkippedBackend(backend=skip.backend, reason=skip.reason.value)
                     for skip in result.skipped],
            reserve=[QuarantineReserveRow(backend=row.backend, server=row.server, exit=row.exit_ip)
                     for row in result.reserve],
            reserve_skipped=[QuarantineReserveSkipped(backend=skip.backend, reason=skip.reason.value)
                             for skip in result.reserve_skipped],
        )
        for result in results
    ])


@router.get("/rules", response_model=HAProxyRulesListResponse)
async def list_rules():
    """Get all configured rules"""
    manager = get_haproxy_manager()
    rules = await asyncio.to_thread(manager.parse_rules)

    return HAProxyRulesListResponse(
        count=len(rules),
        rules=[_rule_to_response(r) for r in rules]
    )


@router.get("/rules/{name}", response_model=HAProxyRuleResponse)
async def get_rule(name: str):
    """Get specific rule by name"""
    manager = get_haproxy_manager()
    rule = await asyncio.to_thread(manager.get_rule, name)

    if not rule:
        raise HTTPException(status_code=404)

    return _rule_to_response(rule)


@router.post("/rules", response_model=HAProxyActionResponse)
async def create_rule(rule_data: HAProxyRuleCreate):
    """Create new routing rule"""
    manager = get_haproxy_manager()
    
    rule = HAProxyRule(
        name=rule_data.name,
        rule_type=rule_data.rule_type,
        listen_port=rule_data.listen_port,
        target_ip=rule_data.target_ip,
        target_port=rule_data.target_port,
        cert_domain=rule_data.cert_domain,
        target_ssl=rule_data.target_ssl,
        send_proxy=rule_data.send_proxy,
        accept_proxy=rule_data.accept_proxy,
        use_wildcard=rule_data.use_wildcard,
    )

    async with _config_lock:
        success, message = await asyncio.to_thread(manager.add_rule, rule)

    if success:
        logger.info(
            f"HAProxy rule created: {rule.name} ({rule.rule_type}) port={rule.listen_port} "
            f"send_proxy={rule.send_proxy} accept_proxy={rule.accept_proxy}"
        )

    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.put("/rules/{name}", response_model=HAProxyActionResponse)
async def update_rule(name: str, updates: HAProxyRuleUpdate):
    """Update existing rule"""
    manager = get_haproxy_manager()
    
    update_dict = updates.model_dump(exclude_none=True)
    if not update_dict:
        raise HTTPException(status_code=400, detail="No fields to update")

    async with _config_lock:
        success, message = await asyncio.to_thread(manager.update_rule, name, update_dict)

    if success:
        logger.info(f"HAProxy rule updated: {name} with {update_dict}")

    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.delete("/rules/{name}", response_model=HAProxyActionResponse)
async def delete_rule(name: str):
    """Delete routing rule"""
    manager = get_haproxy_manager()
    
    async with _config_lock:
        rule = await asyncio.to_thread(manager.get_rule, name)
        rule_type = rule.rule_type if rule else "unknown"

        success, message = await asyncio.to_thread(manager.delete_rule, name)

    if success:
        logger.info(f"HAProxy rule deleted: {name} ({rule_type})")

    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.post("/reload", response_model=HAProxyActionResponse)
async def reload_haproxy():
    """Reload HAProxy configuration (graceful, via SIGHUP)"""
    manager = get_haproxy_manager()
    success, message = await asyncio.to_thread(manager.reload)

    if not success:
        raise HTTPException(status_code=500, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.post("/restart", response_model=HAProxyActionResponse)
async def restart_haproxy():
    """Restart HAProxy service (full restart)"""
    manager = get_haproxy_manager()
    success, message = await asyncio.to_thread(manager.restart)

    if not success:
        raise HTTPException(status_code=500, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.post("/start", response_model=HAProxyActionResponse)
async def start_haproxy():
    """Start HAProxy service"""
    manager = get_haproxy_manager()
    success, message = await asyncio.to_thread(manager.start_haproxy)

    if not success:
        raise HTTPException(status_code=500, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.post("/stop", response_model=HAProxyActionResponse)
async def stop_haproxy():
    """Stop HAProxy service"""
    manager = get_haproxy_manager()
    success, message = await asyncio.to_thread(manager.stop_haproxy)

    if not success:
        raise HTTPException(status_code=500, detail=message)
    
    return HAProxyActionResponse(success=True, message=message)


@router.post("/validate", response_model=HAProxyValidateResponse)
async def validate_config():
    """Validate HAProxy configuration"""
    manager = get_haproxy_manager()
    is_valid, message = await asyncio.to_thread(manager.check_config)

    return HAProxyValidateResponse(valid=is_valid, message=message)


@router.get("/config", response_model=HAProxyConfigResponse)
async def get_config():
    """Get full HAProxy configuration"""
    manager = get_haproxy_manager()
    content = await asyncio.to_thread(manager.get_config)
    
    return HAProxyConfigResponse(
        content=content,
        path=str(manager.config_path)
    )


@router.post("/config/apply", response_model=ConfigApplyResponse)
async def apply_config(request: ConfigApplyRequest):
    """Apply HAProxy config from panel (replaces file and optionally reloads)"""
    if haproxy_config_runs_code(request.config_content) and (denied := exec_denial_response()):
        return denied
    manager = get_haproxy_manager()
    async with _config_lock:
        success, message, reloaded = await asyncio.to_thread(
            manager.apply_config,
            config_content=request.config_content,
            reload_after=request.reload_after,
            ensure_started=request.ensure_started
        )

    if success:
        logger.info(f"HAProxy config applied from panel (reloaded: {reloaded})")
        get_loss_probe().request_refresh()
        get_removed_rows().request_sweep()

    return ConfigApplyResponse(
        success=success,
        message=message,
        config_valid=success,
        reloaded=reloaded
    )


@router.get("/certs", response_model=HAProxyCertsResponse)
async def get_available_certificates():
    """Get list of available SSL certificates"""
    manager = get_haproxy_manager()
    certs = await asyncio.to_thread(manager.get_available_certs)
    
    return HAProxyCertsResponse(certificates=certs)


@router.get("/certs/all", response_model=AllCertificatesResponse)
async def get_all_certificates():
    """Get detailed information about all certificates"""
    manager = get_haproxy_manager()
    certs = await asyncio.to_thread(manager.get_all_certs_info)

    return AllCertificatesResponse(
        certificates=certs,
        count=len(certs)
    )


@router.get("/certs/{domain}", response_model=CertificateInfo)
async def get_certificate_info(domain: str):
    """Get detailed certificate information"""
    manager = get_haproxy_manager()
    info = await asyncio.to_thread(manager.get_cert_info, domain)

    if not info:
        raise HTTPException(status_code=404)
    
    return CertificateInfo(**info)


@router.post("/certs/generate", response_model=CertificateGenerateResponseExtended)
async def generate_certificate(request: CertificateGenerateRequest):
    """Generate new Let's Encrypt certificate using certbot"""
    manager = get_haproxy_manager()

    async with _config_lock:
        success, message, error_log = await manager.generate_certificate(
            domain=request.domain,
            email=request.email,
            method=request.method
        )

    if not success:
        return CertificateGenerateResponseExtended(
            success=False,
            message=message,
            domain=request.domain,
            error_log=error_log
        )
    
    return CertificateGenerateResponseExtended(
        success=True,
        message=message,
        domain=request.domain,
        error_log=None
    )


@router.post("/certs/renew", response_model=CertificateRenewResponse)
async def renew_certificates():
    """Renew all Let's Encrypt certificates"""
    logger.info("API: Received request to renew all certificates")
    manager = get_haproxy_manager()

    async with _config_lock:
        success, message, renewed = await manager.renew_certificates()
    
    logger.info(f"API: Certificate renewal completed - success={success}, renewed={len(renewed)}")
    return CertificateRenewResponse(
        success=success,
        message=message,
        renewed_domains=renewed
    )


@router.post("/certs/{domain}/renew", response_model=CertificateRenewSingleResponse)
async def renew_single_certificate(domain: str):
    """Renew specific Let's Encrypt certificate"""
    logger.info(f"API: Received request to renew certificate for {domain}")
    manager = get_haproxy_manager()

    async with _config_lock:
        success, message, output_log = await manager.renew_certificate(domain)
    
    logger.info(f"API: Certificate renewal for {domain} completed - success={success}")
    return CertificateRenewSingleResponse(
        success=success,
        message=message,
        domain=domain,
        output_log=output_log
    )


@router.delete("/certs/{domain}", response_model=CertificateDeleteResponse)
async def delete_certificate(domain: str):
    """Delete certificate for a domain"""
    manager = get_haproxy_manager()
    async with _config_lock:
        success, message = await asyncio.to_thread(manager.delete_certificate, domain)

    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return CertificateDeleteResponse(
        success=True,
        message=message,
        domain=domain
    )


@router.post("/certs/upload", response_model=CertificateUploadResponse)
async def upload_certificate(request: CertificateUploadRequest):
    """Upload custom certificate (cert + key)"""
    manager = get_haproxy_manager()

    async with _config_lock:
        success, message = await asyncio.to_thread(
            manager.upload_certificate,
            domain=request.domain,
            cert_content=request.cert_content,
            key_content=request.key_content
        )

    if not success:
        raise HTTPException(status_code=400, detail=message)
    
    return CertificateUploadResponse(
        success=True,
        message=message,
        domain=request.domain
    )


# ==================== Firewall Management Endpoints ====================

@router.get("/firewall/status", response_model=FirewallStatusResponse)
async def get_firewall_status():
    """Get firewall (UFW) status"""
    fw = get_firewall_manager()
    status = await asyncio.to_thread(fw.get_status)

    return FirewallStatusResponse(**status)


@router.get("/firewall/rules", response_model=FirewallRulesResponse)
async def list_firewall_rules():
    """Get all firewall rules"""
    fw = get_firewall_manager()
    rules = await asyncio.to_thread(fw.list_rules)
    active = await asyncio.to_thread(fw.is_active)

    return FirewallRulesResponse(
        rules=[
            FirewallRule(
                number=r.number,
                port=r.port,
                protocol=r.protocol,
                action=r.action,
                from_ip=r.from_ip,
                direction=r.direction,
                ipv6=r.ipv6
            )
            for r in rules
        ],
        count=len(rules),
        active=active
    )


@router.post("/firewall/allow", response_model=FirewallActionResponse)
async def allow_port(request: FirewallActionRequest):
    """Open port in firewall"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(
        fw.add_rule, request.port, request.protocol
    )

    if success:
        logger.info(f"Firewall: allowed port {request.port}/{request.protocol}")
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


@router.post("/firewall/deny", response_model=FirewallActionResponse)
async def deny_port(request: FirewallActionRequest):
    """Close port in firewall"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(
        fw.remove_rule, request.port, request.protocol
    )

    if success:
        logger.info(f"Firewall: denied port {request.port}/{request.protocol}")
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


@router.delete("/firewall/{port}", response_model=FirewallActionResponse)
async def delete_firewall_rule(port: int, protocol: str = "tcp"):
    """Remove firewall rule by port"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(fw.remove_rule, port, protocol)

    if success:
        logger.info(f"Firewall: deleted rule for port {port}/{protocol}")
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


@router.post("/firewall/rule", response_model=FirewallActionResponse)
async def add_advanced_firewall_rule(request: FirewallAdvancedActionRequest):
    """Add firewall rule with full control (action, from_ip, direction)"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(
        fw.add_advanced_rule,
        port=request.port,
        protocol=request.protocol,
        action=request.action,
        from_ip=request.from_ip,
        direction=request.direction
    )

    if success:
        logger.info(f"Firewall: added advanced rule - {request.action} {request.direction} "
                   f"port {request.port}/{request.protocol} from {request.from_ip or 'Anywhere'}")
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


@router.delete("/firewall/rule/{rule_number}", response_model=FirewallActionResponse)
async def delete_firewall_rule_by_number(rule_number: int):
    """Remove firewall rule by its number"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(fw.remove_rule_by_number, rule_number)

    if success:
        logger.info(f"Firewall: deleted rule #{rule_number}")
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


@router.post("/firewall/enable", response_model=FirewallActionResponse)
async def enable_firewall():
    """Enable UFW firewall"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(fw.enable)

    if success:
        logger.info("Firewall enabled via API")
        get_dnat_manager().request_recheck()
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


@router.post("/firewall/disable", response_model=FirewallActionResponse)
async def disable_firewall():
    """Disable UFW firewall"""
    fw = get_firewall_manager()
    success, message, error_log = await asyncio.to_thread(fw.disable)

    if success:
        logger.info("Firewall disabled via API")
        get_dnat_manager().request_recheck()
    
    return FirewallActionResponse(
        success=success,
        message=message,
        error_log=error_log
    )


