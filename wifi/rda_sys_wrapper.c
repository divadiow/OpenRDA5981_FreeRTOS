#include <stdio.h>
#include <string.h>
#include <FreeRTOS.h>
#include <task.h>
#include <semphr.h>
#include <timers.h>

#include <errno.h>
#include "rda5981.h"
#include "rda_def.h"
#include "core_cm4.h"

#define NO_ERR  0
#define ERR     -1

//#define RDA_SYS_DEBUG
#ifdef RDA_SYS_DEBUG
#define RDA_SYS_PRINT(fmt, ...) do {\
            printf(fmt, ##__VA_ARGS__);\
    } while (0)
#else
#define RDA_SYS_PRINT(fmt, ...)
#endif

static inline BaseType_t rda_in_isr(void)
{
    return (__get_IPSR() != 0U) ? pdTRUE : pdFALSE;
}

/**
 * @brief     : get current time in units of micro second
 * @param[in] :
 * @param[out]:
 * @return    : return time value with uint32 type
 */
uint64_t rda_get_cutime_ms(void)
{
    return ((uint64_t)xTaskGetTickCount() * 1000) /*/ configTICK_RATE_HZ*/;
}

typedef struct
{
    TimerHandle_t timer;
    void (*usecb)(void*);
    void* usearg;
} rda_timer;

static void rda_timewrapper(TimerHandle_t xTimer)
{

    rda_timer* ctx = (rda_timer*)pvTimerGetTimerID(xTimer);

    if(ctx && ctx->usecb)
        ctx->usecb(ctx->usearg);
}

r_u64 rda_get_cur_time_ms(r_void)
{

    return (uint32_t)((xTaskGetTickCount() * 1000) / configTICK_RATE_HZ);
}

void* rda_alarm_create(void* func, uint32_t data)
{

    rda_timer* ctx;

    ctx = (rda_timer*)pvPortMalloc(sizeof(rda_timer));
    if(ctx == NULL)
    {
        return NULL;
    }

    ctx->usecb = (void (*)(void*))func;
    ctx->usearg = (void*)data;

    ctx->timer = xTimerCreate(
        "RDA",
        pdMS_TO_TICKS(1000),
        pdFALSE,
        ctx,
        rda_timewrapper);

    if(ctx->timer == NULL)
    {
        vPortFree(ctx);
        return NULL;
    }

    return ctx;
}

/**
 * @brief     : delete an alarm with given handle, then reset the handle
 * @param[in] : *handle(pointer to the timer structure)
 * @param[out]: **handle(address of the handle variable)
 * @return    :
 */
int32_t rda_alarm_delete(void* handle)
{

    rda_timer* ctx = (rda_timer*)handle;

    if(ctx == NULL)
    {
        return ERR;
    }

    xTimerDelete(ctx->timer, portMAX_DELAY);

    vPortFree(ctx);

    return NO_ERR;
}

/* timer for fw */
int32_t rda_alarm_delete_fw(void **rdaalarm)
{

    int32_t res = rda_alarm_delete((void *)*rdaalarm);
    *rdaalarm = NULL;
    return res;
}

/**
 * @brief     : start an alarm, raise a function call after given timeout delay
 * @param[in] : handle(pointer to the timer structure)/timeout(micro second)
 * @param[out]:
 * @return    :
 */
int32_t rda_alarm_start(void* handle, uint32_t timeout_ms)
{

    rda_timer* ctx = (rda_timer*)handle;

    if(ctx == NULL || rda_in_isr())
        return ERR;

    if(xTimerChangePeriod(ctx->timer,
        pdMS_TO_TICKS(timeout_ms),
        portMAX_DELAY) != pdPASS)
        return ERR;

    if(xTimerStart(ctx->timer,
        portMAX_DELAY) != pdPASS)
        return ERR;

    return NO_ERR;
}

/**
 * @brief     : stop an alarm, will not raise a function call any more
 * @param[in] : handle(pointer to the timer structure)
 * @param[out]:
 * @return    :
 */
int32_t rda_alarm_stop(void* handle)
{

    rda_timer* ctx = (rda_timer*)handle;

    if(ctx == NULL)
    {
        return ERR;
    }

    return (xTimerStop(ctx->timer, portMAX_DELAY) == pdPASS)
        ? NO_ERR
        : ERR;
}



/* Semaphore */
void* rda_sem_create(uint32_t count)
{

    SemaphoreHandle_t sem;

    if(count == 0)
        sem = xSemaphoreCreateBinary();
    else
        sem = xSemaphoreCreateCounting(255, count);

    return (void*)sem;
}


int32_t rda_sem_wait(void* sem, uint32_t timeout_ms)
{

    /* Cannot block in ISR */
    if(rda_in_isr())
        return ERR;

    return (xSemaphoreTake((SemaphoreHandle_t)sem,
        pdMS_TO_TICKS(timeout_ms)) == pdTRUE)
        ? NO_ERR
        : ERR;
}


int32_t rda_sem_release(void* sem)
{

    if(rda_in_isr())
    {
        BaseType_t higher_priority_task_woken = pdFALSE;

        if(xSemaphoreGiveFromISR((SemaphoreHandle_t)sem,
            &higher_priority_task_woken) != pdTRUE)
        {
            return ERR;
        }

        portYIELD_FROM_ISR(higher_priority_task_woken);
        return NO_ERR;
    }

    return (xSemaphoreGive((SemaphoreHandle_t)sem) == pdTRUE)
        ? NO_ERR
        : ERR;
}


int32_t rda_sem_delete(void* sem)
{

    /* Deleting kernel objects from ISR is not supported */
    if(rda_in_isr())
        return ERR;

    vSemaphoreDelete((SemaphoreHandle_t)sem);
    return NO_ERR;
}

/* Queue */
typedef struct
{
    QueueHandle_t queue;
    uint32_t msg_size;
} rda_queue_handle;


void* rda_queue_create(uint32_t max_msg, uint32_t msg_size)
{

    rda_queue_handle* h;

    h = pvPortMalloc(sizeof(*h));

    if(h == NULL)
        return NULL;

    h->queue = xQueueCreate(max_msg, msg_size);

    if(h->queue == NULL)
    {
        vPortFree(h);
        return NULL;
    }

    h->msg_size = msg_size;

    return h;
}


int32_t rda_queue_send(void* handler,
    uint32_t msg,
    uint32_t timeout_ms)
{

    rda_queue_handle* h = (rda_queue_handle*)handler;

    if(h == NULL)
        return ERR;

    if(rda_in_isr())
    {
        BaseType_t higher_priority_task_woken = pdFALSE;

        if(xQueueSendFromISR(h->queue,
            (void*)msg,
            &higher_priority_task_woken) != pdPASS)
        {
            return ERR;
        }

        portYIELD_FROM_ISR(higher_priority_task_woken);
        return NO_ERR;
    }

    return (xQueueSend(h->queue,
        (void*)msg,
        pdMS_TO_TICKS(timeout_ms)) == pdPASS)
        ? NO_ERR
        : ERR;
}

int32_t rda_queue_recv(void* handler,
    uint32_t msg,
    uint32_t timeout_ms)
{

    rda_queue_handle* h = (rda_queue_handle*)handler;

    if(h == NULL)
        return ERR;

    /* Queue receive from ISR exists, but blocking is impossible */
    if(rda_in_isr())
    {
        BaseType_t higher_priority_task_woken = pdFALSE;

        if(xQueueReceiveFromISR(h->queue,
            (void*)msg,
            &higher_priority_task_woken) != pdPASS)
        {
            return ERR;
        }

        portYIELD_FROM_ISR(higher_priority_task_woken);
        return NO_ERR;
    }

    return (xQueueReceive(h->queue,
        (void*)msg,
        pdMS_TO_TICKS(timeout_ms)) == pdPASS)
        ? NO_ERR
        : ERR;
}


int32_t rda_queue_free(void* handler)
{

    rda_queue_handle* h = (rda_queue_handle*)handler;

    if(h == NULL || rda_in_isr())
        return ERR;

    vQueueDelete(h->queue);
    vPortFree(h);

    return NO_ERR;
}

/* Mutex */
/* Mutex */
void* rda_mutex_create(void)
{

    return (void*)xSemaphoreCreateMutex();
}


int32_t rda_mutex_wait(void* mutex, uint32_t timeout_ms)
{

    if(mutex == NULL)
        return ERR;

    /* Mutex operations cannot be done from ISR context */
    if(rda_in_isr())
    {
        printf("rda_mutex_wait isr\n");
        return ERR;
    }

    return (xSemaphoreTake((SemaphoreHandle_t)mutex,
        pdMS_TO_TICKS(timeout_ms)) == pdTRUE)
        ? NO_ERR
        : ERR;
}


int32_t rda_mutex_realease(void* mutex)
{

    if(mutex == NULL)
        return ERR;

    /* Mutex operations cannot be done from ISR context */
    if(rda_in_isr())
    {
        printf("rda_mutex_release isr\n");
        return ERR;
    }

    return (xSemaphoreGive((SemaphoreHandle_t)mutex) == pdTRUE)
        ? NO_ERR
        : ERR;
}


int32_t rda_mutex_delete(void* mutex)
{

    if(mutex == NULL)
        return ERR;

    /* Cannot delete RTOS objects from ISR context */
    if(rda_in_isr())
    {
        printf("rda_mutex_delete isr\n");
        return ERR;
    }

    vSemaphoreDelete((SemaphoreHandle_t)mutex);
    return NO_ERR;
}

/* Thread */
void* rda_thread_new(const uint8_t* name,
    void(*thread)(void*),
    void* arg,
    uint32_t stacksize,
    int32_t priority)
{

    TaskHandle_t task;

    if(xTaskCreate(
        (TaskFunction_t)thread,
        (const char*)name,
        stacksize / sizeof(StackType_t),
        arg,
        priority,
        &task) != pdPASS)
    {
        return NULL;
    }

    return task;
}

int32_t rda_thread_delete(void* id)
{

    vTaskDelete((TaskHandle_t)id);
    return NO_ERR;
}

void* rda_thread_get_id(void)
{

    return xTaskGetCurrentTaskHandle();
}

int32_t rda_thread_yeild(void)
{

    taskYIELD();
    return NO_ERR;
}

void rda_msleep(uint32_t ms)
{

    vTaskDelay(pdMS_TO_TICKS(ms));
}

////#define CONFIG_DISABLE_ALL_INT
#define CRI_SEC_START_PRI_LEVEL 0xF8
#define CRI_SEC_END_PRI_LEVEL   0x00
static r_u32 g_critical_sec_counter = 0U;
#if defined(CONFIG_DISABLE_ALL_INT)
static r_u32 g_critical_ctxt_saved = 0U;
#endif /* CONFIG_DISABLE_ALL_INT */
r_void rda_critical_sec_start(r_void)
{
    if(__get_IPSR() == 0U)
    {
        if(0U == g_critical_sec_counter)
        {
#if defined(CONFIG_DISABLE_ALL_INT)
            g_critical_ctxt_saved = __disable_irq();
#else  /* CONFIG_DISABLE_ALL_INT */
            __set_BASEPRI(CRI_SEC_START_PRI_LEVEL);
#endif /* CONFIG_DISABLE_ALL_INT */
        }
        g_critical_sec_counter++;
    }
}

r_void rda_critical_sec_end(r_void)
{
    if(__get_IPSR() == 0U)
    {
        g_critical_sec_counter--;
        if(0U == g_critical_sec_counter)
        {
#if defined(CONFIG_DISABLE_ALL_INT)
            __set_PRIMASK(g_critical_ctxt_saved);
#else  /* CONFIG_DISABLE_ALL_INT */
            __set_BASEPRI(CRI_SEC_END_PRI_LEVEL);
#endif /* CONFIG_DISABLE_ALL_INT */
        }
    }
}

//void rda_critical_sec_start(void)
//{
//    taskENTER_CRITICAL();
//}
//
//void rda_critical_sec_end(void)
//{
//    taskEXIT_CRITICAL();
//}
static uint32_t rda_critical_nesting;

//void rda_critical_sec_start(void)
//{
//    if(__get_IPSR() == 0U)
//    {
//        if(rda_critical_nesting++ == 0)
//        {
//            taskENTER_CRITICAL();
//        }
//    }
//}
//
//void rda_critical_sec_end(void)
//{
//    if(__get_IPSR() == 0U)
//    {
//        if(rda_critical_nesting > 0)
//        {
//            if(--rda_critical_nesting == 0)
//            {
//                taskEXIT_CRITICAL();
//            }
//        }
//    }
//}

void * rda_create_interrupt(uint32_t vec, uint32_t pri, void *isr)
{
    NVIC_SetPriority((IRQn_Type)vec, (uint32_t) pri);
    NVIC_SetVector((IRQn_Type)vec, (uint32_t) isr);

    return NULL;
}

void rda_delete_interrupt(uint32_t vec)
{
    NVIC_SetVector((IRQn_Type)vec, 0);
}

void rda_enable_interrupt(uint32_t vec)
{
    NVIC_EnableIRQ((IRQn_Type)vec);
}

void rda_disable_interrupt(uint32_t vec)
{
    NVIC_DisableIRQ((IRQn_Type)vec);
}


#include "serial_api.h"
#include <stdarg.h>
extern int stdio_uart_inited;
extern serial_t stdio_uart;
void __wrap_printf(const char* format, ...)
{
    va_list arg;
    va_start(arg, format);
    __wrap_vfprintf(format, arg);
    va_end(arg);
}

void __wrap_vfprintf(const char* format, va_list arg)
{
    //core_util_critical_section_enter();
    char buffer[128];
    int size = vsprintf(buffer, format, arg);
    if(size > 0)
    {
        if(!stdio_uart_inited)
        {
            serial_init(&stdio_uart, STDIO_UART_TX, STDIO_UART_RX);
        }
        for(int i = 0; i < size; i++)
        {
            serial_putc(&stdio_uart, buffer[i]);
        }
    }
    //core_util_critical_section_exit();
}
void* aos_malloc(unsigned int size)
{
    return pvPortMalloc(size);
}
//void aos_alloc_trace(void* addr, size_t allocator);
void aos_free(void* mem)
{
    vPortFree(mem);
}
//void* aos_realloc(void* mem, unsigned int size);
void* __wrap_realloc(void* mem, unsigned int size)
{
    return pvPortRealloc(mem, size);
}

char* r_strcat(char* s1, const char* s2)
{
    return strcat(s1, s2);
}
void* __wrap_malloc(unsigned int size)
{
    return pvPortMalloc(size);
}
void __wrap_free(void* mem)
{
    vPortFree(mem);
}