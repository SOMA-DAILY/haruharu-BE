package org.son.haruharu.batch.roomreconcile;

import java.time.LocalDateTime;
import java.util.List;
import java.util.UUID;

import org.junit.jupiter.api.DisplayName;
import org.junit.jupiter.api.Test;
import org.son.haruharu.domain.room.business.FinalSelectionResolver;
import org.son.haruharu.domain.room.business.RoomStatusTransitionService;
import org.son.haruharu.domain.room.implement.Room;
import org.son.haruharu.domain.room.implement.RoomReader;
import org.son.haruharu.domain.room.implement.RoomStatus;
import org.springframework.batch.core.job.Job;
import org.springframework.batch.core.job.parameters.JobParametersBuilder;
import org.springframework.batch.core.launch.JobOperator;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.test.context.SpringBootTest;
import org.springframework.boot.webmvc.test.autoconfigure.AutoConfigureMockMvc;
import org.springframework.test.annotation.DirtiesContext;
import org.springframework.test.context.ActiveProfiles;
import org.springframework.test.context.DynamicPropertyRegistry;
import org.springframework.test.context.DynamicPropertySource;
import org.springframework.test.context.bean.override.mockito.MockitoBean;
import org.springframework.test.web.servlet.MockMvc;
import org.testcontainers.containers.PostgreSQLContainer;
import org.testcontainers.junit.jupiter.Container;
import org.testcontainers.junit.jupiter.Testcontainers;

import static org.hamcrest.Matchers.contains;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.BDDMockito.given;
import static org.mockito.Mockito.doThrow;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@SpringBootTest
@AutoConfigureMockMvc
@ActiveProfiles("test")
@Testcontainers
@DirtiesContext(classMode = DirtiesContext.ClassMode.AFTER_CLASS)
class RoomFailureReportIntegrationTest {

    @Container
    static final PostgreSQLContainer<?> POSTGRES = new PostgreSQLContainer<>("postgres:16-alpine");

    @DynamicPropertySource
    static void properties(DynamicPropertyRegistry registry) {
        registry.add("spring.datasource.url", POSTGRES::getJdbcUrl);
        registry.add("spring.datasource.username", POSTGRES::getUsername);
        registry.add("spring.datasource.password", POSTGRES::getPassword);
        registry.add("spring.datasource.driver-class-name", POSTGRES::getDriverClassName);
        registry.add("spring.jpa.properties.hibernate.dialect", () -> "org.hibernate.dialect.PostgreSQLDialect");
    }

    @MockitoBean RoomReader roomReader;
    @MockitoBean RoomStatusTransitionService transitionService;
    @MockitoBean FinalSelectionResolver resolver;

    @Autowired JobOperator jobOperator;
    @Autowired Job roomReconcileJob;
    @Autowired MockMvc mockMvc;
    @Value("${haruharu.batch.internal.token}") String token;

    @Test
    @DisplayName("일부 방이 실패해도 나머지를 처리하고 완료 이력에서 단계별 실패 방을 조회한다")
    void givenPartialFailures_whenReadingPersistedExecution_thenReturnsFailedRoomsByStage() throws Exception {
        Room first = endedRoom(11L);
        Room second = endedRoom(12L);
        given(roomReader.getReconcilable()).willReturn(List.of(first, second, endedRoom(13L)));
        given(transitionService.transition(any(), any())).willThrow(new IllegalStateException("transition"))
                .willReturn(true, true);
        doThrow(new IllegalStateException("resolve")).when(resolver).resolveForRoom(eq(11L), any());
        doThrow(new IllegalStateException("resolve")).when(resolver).resolveForRoom(eq(12L), any());

        var parameters = new JobParametersBuilder().addString("bucket", UUID.randomUUID().toString()).toJobParameters();
        long id = jobOperator.start(roomReconcileJob, parameters).getId();

        mockMvc.perform(get("/internal/batch/executions/{id}", id).header("X-Internal-Token", token))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.data.status").value("COMPLETED"))
                .andExpect(jsonPath("$.data.steps[0].write_count").value(2))
                .andExpect(jsonPath("$.data.room_failures.transition", contains(11)))
                .andExpect(jsonPath("$.data.room_failures.resolve", contains(11, 12)));
    }

    private Room endedRoom(long id) {
        LocalDateTime start = LocalDateTime.now().minusDays(4);
        return new Room(id, RoomStatus.PENDING, start.toLocalDate(), 3, start, null,
                start, start.plusDays(2), start.plusHours(61), start.plusHours(62), start.plusDays(3));
    }
}
