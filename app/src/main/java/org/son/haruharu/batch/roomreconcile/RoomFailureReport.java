package org.son.haruharu.batch.roomreconcile;

import org.son.haruharu.domain.room.business.RoomStatusReconciler;
import org.springframework.batch.infrastructure.item.ExecutionContext;

/** 부분 실패는 잡의 완료 상태와 별개다. 실행 이력에는 예외 대신 단계별 방 ID만 남긴다. */
public record RoomFailureReport(long[] transition, long[] resolve) {
    private static final String TRANSITION = "roomReconcile.failedTransitions";
    private static final String RESOLVE = "roomReconcile.failedResolutions";

    static void recordIn(ExecutionContext context, RoomStatusReconciler.Result result) {
        // 재시작 시 이전 실행의 컨텍스트가 복사될 수 있으므로 성공한 단계의 이전 값도 비운다.
        context.put(TRANSITION, result.failedTransitions().stream().mapToLong(Long::longValue).toArray());
        context.put(RESOLVE, result.failedResolutions().stream().mapToLong(Long::longValue).toArray());
    }

    public static RoomFailureReport from(ExecutionContext context) {
        long[] transition = context.get(TRANSITION, long[].class, new long[0]);
        long[] resolve = context.get(RESOLVE, long[].class, new long[0]);
        return transition.length == 0 && resolve.length == 0 ? null : new RoomFailureReport(transition, resolve);
    }
}
