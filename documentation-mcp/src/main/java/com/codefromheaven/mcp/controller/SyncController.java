package com.codefromheaven.mcp.controller;

import com.codefromheaven.mcp.SyncEngine;
import lombok.RequiredArgsConstructor;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;
import reactor.core.publisher.Mono;
import reactor.core.scheduler.Schedulers;

@RestController
@RequestMapping("/api/sync")
@RequiredArgsConstructor
public class SyncController {

    private final SyncEngine syncEngine;

    @PostMapping
    public Mono<ResponseEntity<SyncEngine.SyncResult>> triggerSync() {
        return Mono.fromCallable(syncEngine::triggerManualSync)
                .subscribeOn(Schedulers.boundedElastic())
                .map(result -> result.success()
                        ? ResponseEntity.ok(result)
                        : ResponseEntity.internalServerError().body(result));
    }
}
