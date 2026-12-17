package com.codefromheaven.mcp.controller;

import com.codefromheaven.mcp.SyncEngine;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.mockito.Mock;
import org.mockito.junit.jupiter.MockitoExtension;
import org.springframework.test.web.reactive.server.WebTestClient;

import static org.mockito.Mockito.times;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;

@ExtendWith(MockitoExtension.class)
class SyncControllerTest {

    @Mock
    private SyncEngine syncEngine;

    private WebTestClient webTestClient;

    @BeforeEach
    void setUp() {
        webTestClient = WebTestClient.bindToController(new SyncController(syncEngine)).build();
    }

    @Test
    void triggerSync_shouldReturn200WhenSyncSucceeds() {
        SyncEngine.SyncResult result = new SyncEngine.SyncResult(true, true, 125L, "Documents updated and indexed.");
        when(syncEngine.triggerManualSync()).thenReturn(result);

        webTestClient.post()
                .uri("/api/sync")
                .exchange()
                .expectStatus().isOk()
                .expectBody()
                .jsonPath("$.success").isEqualTo(true)
                .jsonPath("$.updated").isEqualTo(true)
                .jsonPath("$.durationMs").isEqualTo(125)
                .jsonPath("$.message").isEqualTo("Documents updated and indexed.");

        verify(syncEngine, times(1)).triggerManualSync();
    }

    @Test
    void triggerSync_shouldReturn500WhenSyncFails() {
        SyncEngine.SyncResult result = new SyncEngine.SyncResult(false, false, 50L, "Sync failed: Disk error");
        when(syncEngine.triggerManualSync()).thenReturn(result);

        webTestClient.post()
                .uri("/api/sync")
                .exchange()
                .expectStatus().is5xxServerError()
                .expectBody()
                .jsonPath("$.success").isEqualTo(false)
                .jsonPath("$.updated").isEqualTo(false)
                .jsonPath("$.message").isEqualTo("Sync failed: Disk error");

        verify(syncEngine, times(1)).triggerManualSync();
    }
}
