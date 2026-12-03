<template>
  <div class="flex flex-col overflow-y-auto">
    <LayoutHeader>
      <template #left-header>
        <Breadcrumbs :items="breadcrumbs" />
      </template>

      <template #right-header>
        <CustomActions
          v-if="template.data?._customActions"
          :actions="template.data?._customActions"
        />
      </template>
    </LayoutHeader>

    <!-- Container -->
    <div
      class="flex flex-col gap-5 py-6 h-full flex-1 self-center overflow-auto mx-auto w-full max-w-4xl px-5"
    >
      <div
        v-if="isCustomerPortal"
        class="overflow-hidden rounded-2xl border border-gray-200 bg-gray-700 shadow-sm"
        :style="portalPrimaryStyle"
      >
        <div
          class="h-1 bg-gray-300"
          :style="portalAccentStyle"
        ></div>

        <div class="flex items-center gap-4 px-5 py-4">
          <div
            v-if="customerPortalProfile.logo"
            class="flex h-14 w-24 shrink-0 items-center justify-center rounded-xl bg-white p-2 shadow-sm ring-1 ring-gray-200 sm:w-36"
          >
            <img
              :src="customerPortalProfile.logo"
              :alt="customerPortalProfile.customer_name"
              class="max-h-10 max-w-full object-contain"
            />
          </div>

          <div>
            <div
              class="text-sm uppercase tracking-[0.22em] text-gray-200"
              :style="portalAccentTextStyle"
            >
              {{ customerPortalProfile.service_desk_name }}
            </div>

            <div
              class="text-xl font-semibold text-white"
              :style="portalForegroundStyle"
            >
              {{ __("Log a Support Request") }}
            </div>

            <div
              class="mt-1 max-w-2xl text-sm text-gray-100"
              :style="portalForegroundStyle"
            >
              {{
                __(
                  "Tell the Telectro team what needs attention and where it is located.",
                )
              }}
            </div>
          </div>
        </div>
      </div>

      <!-- Explicit Customer Portal ticket classification -->
      <fieldset
        v-if="isCustomerPortal"
        class="rounded-xl border border-gray-200 bg-white p-4"
      >
        <legend class="px-1 text-sm font-semibold text-gray-800">
          {{ __("What do you need help with?") }}
          <span class="text-red-600">*</span>
        </legend>

        <div class="mt-2 grid grid-cols-1 gap-3 sm:grid-cols-2">
          <label
            class="flex cursor-pointer gap-3 rounded-lg border border-gray-200 p-4"
          >
            <input
              v-model="customerTicketType"
              type="radio"
              name="customer_ticket_type"
              value="Faults"
              class="mt-1"
            />
            <span>
              <span class="block font-medium text-gray-800">
                {{ __("Report a Fault") }}
              </span>
              <span class="mt-1 block text-sm text-gray-500">
                {{
                  __(
                    "Something is broken, unavailable or not working correctly.",
                  )
                }}
              </span>
            </span>
          </label>

          <label
            class="flex cursor-pointer gap-3 rounded-lg border border-gray-200 p-4"
          >
            <input
              v-model="customerTicketType"
              type="radio"
              name="customer_ticket_type"
              value="Service Request"
              class="mt-1"
            />
            <span>
              <span class="block font-medium text-gray-800">
                {{ __("Request a Service") }}
              </span>
              <span class="mt-1 block text-sm text-gray-500">
                {{
                  __(
                    "I need something supplied, changed, configured or arranged.",
                  )
                }}
              </span>
            </span>
          </label>
        </div>
      </fieldset>

      <!-- custom fields descriptions -->
      <div v-if="Boolean(template.data?.about)" class="">
        <div
          class="prose-f"
          v-html="sanitize(template.data.about)"
        ></div>
      </div>

      <!-- custom fields -->
      <div
        v-if="Boolean(visibleFields)"
        class="grid grid-cols-1 gap-4 sm:grid-cols-3"
      >
        <UniInput
          v-for="field in visibleFields"
          :key="field.fieldname"
          :field="field"
          :value="templateFields[field.fieldname]"
          @change="
            (e) =>
              handleOnFieldChange(
                e,
                field.fieldname,
                field.fieldtype,
              )
          "
        />
      </div>

      <!-- Customer Campus and optional fault location -->
      <div
        v-if="isCustomerPortal"
        class="rounded border border-gray-200 bg-white p-4 space-y-3"
      >
        <div>
          <span class="block text-sm font-medium text-gray-700">
            {{ __("Campus / Location") }}
          </span>

          <span class="block text-sm text-gray-500">
            {{
              __(
                "Select the Campus associated with your request. Available locations are restricted to your Customer organisation.",
              )
            }}
          </span>
        </div>
        <div class="flex flex-col gap-1">
          <span class="text-sm text-gray-700">
            {{ __("Campus") }}
          </span>

          <select
            v-model="selectedCampus"
            class="form-control rounded border border-gray-300 px-3 py-2 text-sm"
            :disabled="campusLoading || customerCampuses.length <= 1"
            @change="handleCampusChange"
          >
            <option
              v-if="customerCampuses.length !== 1"
              value=""
            >
              {{
                campusLoading
                  ? __("Loading Campuses...")
                  : __("Select the affected Campus")
              }}
            </option>

            <option
              v-for="campus in customerCampuses"
              :key="campus.name"
              :value="campus.name"
            >
              {{ campus.location_name || campus.name }}
            </option>
          </select>

          <span
            v-if="
              campusLoaded &&
              customerCampuses.length === 0
            "
            class="text-xs text-red-600"
          >
            {{
              __(
                "No Campus is available for your Customer account. Please contact Telectro.",
              )
            }}
          </span>

          <span
            v-else-if="
              campusLoaded &&
              customerCampuses.length > 1 &&
              !selectedCampus
            "
            class="text-xs text-gray-500"
          >
            {{ __("Select the Campus where the issue is located.") }}
          </span>
        </div>
        <div
          v-if="selectedCampusIsTerminal"
          class="rounded border border-gray-200 bg-gray-50 p-4 text-sm"
        >
          <div class="font-medium text-gray-900">
            {{ __("Selected Campus") }}
          </div>

          <div class="mt-1 text-base text-gray-900">
            {{
              selectedCampusRecord?.location_name ||
              selectedCampusRecord?.name
            }}
          </div>

          <div class="mt-1 text-xs text-gray-500">
            {{
              __(
                "The selected Campus will be sent to Telectro with this support request.",
              )
            }}
          </div>

          <div
            v-if="selectedCampusHasCoordinates"
            class="mt-3 flex flex-wrap gap-2"
          >
            <RouterLink
              :to="{
                name: 'TicketCustomerLocationMap',
                params: {
                  locationId: selectedCampusRecord.name,
                },
              }"
              target="_blank"
              rel="noopener noreferrer"
              class="rounded border border-gray-700 bg-gray-700 px-3 py-1.5 text-sm font-medium text-white hover:opacity-90"
              :style="portalPrimaryStyle"
            >
              {{ __("Aerial view") }}
            </RouterLink>

            <a
              :href="selectedCampusMapUrl"
              target="_blank"
              rel="noopener noreferrer"
              class="rounded border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 hover:bg-gray-50"
            >
              {{ __("Map view") }}
            </a>
          </div>
        </div>

        <template v-if="customerTicketType === 'Faults'">
          <div
            v-if="!selectedCampusIsTerminal"
            class="grid grid-cols-1 gap-3 sm:grid-cols-3"
          >
            <div class="flex flex-col gap-1">
              <span class="text-sm text-gray-700">
                {{ __("Category") }}
              </span>

              <select
                v-model="faultPointCategory"
                class="form-control rounded border border-gray-300 px-3 py-2 text-sm"
                @change="handleFaultPointCategoryChange"
              >
                <option
                  v-for="category in faultPointCategories"
                  :key="category"
                  :value="category"
                >
                  {{ category }}
                </option>
              </select>
            </div>

            <div class="flex flex-col gap-1 sm:col-span-2">
              <span class="text-sm text-gray-700">
                {{ __("Search") }}
              </span>

              <div class="flex gap-2">
                <FormControl
                  v-model="faultPointSearch"
                  type="text"
                  :placeholder="
                    __(
                      'Search within the selected category, e.g. Bakery',
                    )
                  "
                  @keyup.enter="searchFaultPoints"
                />

                <button
                  type="button"
                  class="inline-flex items-center rounded-lg bg-gray-700 px-3 py-1.5 text-sm font-medium text-white shadow-sm hover:opacity-90 disabled:cursor-not-allowed disabled:opacity-60"
                  :style="portalPrimaryStyle"
                  :disabled="faultPointLoading || !selectedCampus"
                  @click="searchFaultPoints"
                >
                  {{
                    faultPointLoading
                      ? __("Searching...")
                      : __("Search")
                  }}
                </button>
              </div>
            </div>
          </div>

          <!-- Selected Fault Point -->
          <div
            v-if="selectedFaultPoint"
            class="rounded border border-gray-200 bg-gray-50 p-4 text-sm"
          >
            <div class="mb-3 flex items-start justify-between gap-3">
              <div>
                <div class="font-medium text-gray-900">
                  {{ selectedFaultPointLabel }}
                </div>

                <div class="text-xs text-gray-500">
                  {{
                    selectedFaultPointIsNonPoint
                      ? __(
                          "This link or area will be sent to Telectro with your ticket.",
                        )
                      : __(
                          "This location will be sent to Telectro with your ticket.",
                        )
                  }}
                </div>
              </div>

              <Button
                :label="__('Clear')"
                theme="gray"
                variant="subtle"
                @click="clearFaultPointSelection"
              />
            </div>

            <div class="grid grid-cols-1 gap-2 sm:grid-cols-3">
              <div>
                <div
                  class="text-xs font-medium uppercase text-gray-500"
                >
                  {{
                    selectedFaultPointIsNonPoint
                      ? __("Fault Asset")
                      : __("Fault Point")
                  }}
                </div>

                <div class="text-gray-900">
                  {{ selectedFaultPoint.location_name }}
                </div>
              </div>

              <div>
                <div
                  class="text-xs font-medium uppercase text-gray-500"
                >
                  {{ __("Category") }}
                </div>

                <div class="text-gray-900">
                  {{ faultPointCategory }}
                </div>
              </div>

              <div>
                <div
                  class="text-xs font-medium uppercase text-gray-500"
                >
                  {{ __("Campus") }}
                </div>

                <div class="text-gray-900">
                  {{ selectedFaultPointCampus }}
                </div>
              </div>

              <div>
                <div
                  class="text-xs font-medium uppercase text-gray-500"
                >
                  {{ __("Map") }}
                </div>

                <div class="text-gray-900">
                  <div
                    v-if="selectedFaultPointHasCoordinates"
                    class="flex flex-wrap gap-2"
                  >
                    <RouterLink
                      :to="{
                        name: 'TicketCustomerLocationMap',
                        params: {
                          locationId: selectedFaultPoint.name,
                        },
                      }"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="rounded border border-gray-700 bg-gray-700 px-3 py-1.5 text-sm font-medium text-white hover:opacity-90"
                      :style="portalPrimaryStyle"
                    >
                      {{ __("Aerial view") }}
                    </RouterLink>

                    <a
                      :href="selectedFaultPointMapUrl"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="rounded border border-gray-300 bg-white px-3 py-1.5 text-sm font-medium text-gray-700 hover:bg-gray-50"
                    >
                      {{ __("Map view") }}
                    </a>
                  </div>

                  <span v-else>
                    {{
                      selectedFaultPointIsNonPoint
                        ? __("Not available for this geometry")
                        : __("Not available")
                    }}
                  </span>
                </div>
              </div>
            </div>
          </div>

          <!-- Telectro Customer Affected Equipment -->
          <div
            v-if="selectedFaultPoint"
            class="space-y-3 rounded border border-gray-200 bg-gray-50 p-4"
          >
            <div>
              <div class="font-medium text-gray-900">
                {{ __("Affected Equipment") }}
              </div>

              <div class="text-xs text-gray-500">
                {{
                  __(
                    "If you know which installed equipment is faulty, select it here. This helps Telectro identify both where the fault is and what is affected.",
                  )
                }}
              </div>
            </div>

            <!-- Selected Equipment -->
            <div
              v-if="selectedEquipment"
              class="rounded border border-gray-200 bg-white p-3"
            >
              <div class="flex items-start justify-between gap-3">
                <div>
                  <div class="font-medium text-gray-900">
                    {{ selectedEquipment.equipment_name }}
                  </div>

                  <div class="mt-1 text-xs text-gray-500">
                    <span v-if="selectedEquipment.equipment_type">
                      {{ selectedEquipment.equipment_type }}
                    </span>

                    <span
                      v-if="
                        selectedEquipment.equipment_type &&
                        (selectedEquipment.manufacturer ||
                          selectedEquipment.model)
                      "
                    >
                      ·
                    </span>

                    <span v-if="selectedEquipment.manufacturer">
                      {{ selectedEquipment.manufacturer }}
                    </span>

                    <span
                      v-if="
                        selectedEquipment.manufacturer &&
                        selectedEquipment.model
                      "
                    >
                      {{ " " }}
                    </span>

                    <span v-if="selectedEquipment.model">
                      {{ selectedEquipment.model }}
                    </span>
                  </div>
                </div>

                <Button
                  :label="__('Clear')"
                  theme="gray"
                  variant="subtle"
                  @click="clearEquipmentSelection"
                />
              </div>
            </div>

            <!-- Equipment Search -->
            <template v-else>
              <div class="flex gap-2">
                <input
                  v-model="equipmentSearch"
                  type="text"
                  class="form-control flex-1"
                  :placeholder="
                    __('Search equipment at this location')
                  "
                  @keyup.enter="searchEquipment"
                />

                <Button
                  :label="
                    equipmentLoading
                      ? __('Searching...')
                      : __('Search')
                  "
                  theme="gray"
                  variant="subtle"
                  :disabled="equipmentLoading"
                  @click="searchEquipment"
                />
              </div>

              <div
                v-if="equipmentResults.length"
                class="max-h-64 space-y-2 overflow-y-auto rounded border border-gray-200 p-2"
              >
                <button
                  v-for="row in equipmentResults"
                  :key="row.name"
                  type="button"
                  class="block w-full rounded border border-gray-200 bg-white px-3 py-2 text-left text-sm hover:bg-gray-50"
                  @click="selectEquipment(row)"
                >
                  <span class="block font-medium text-gray-900">
                    {{ row.equipment_name }}
                  </span>

                  <span class="block text-xs text-gray-500">
                    {{ row.equipment_type || __("Equipment") }}

                    <template
                      v-if="row.manufacturer || row.model"
                    >
                      ·
                      {{
                        [row.manufacturer, row.model]
                          .filter(Boolean)
                          .join(" ")
                      }}
                    </template>
                  </span>
                </button>
              </div>

              <div
                v-else-if="
                  equipmentSearched && !equipmentLoading
                "
                class="text-sm text-gray-500"
              >
                {{
                  __(
                    "No customer-selectable equipment is registered at this location. You can still continue with the support request.",
                  )
                }}
              </div>
            </template>
          </div>

          <!-- Fault Point Loading -->
          <div
            v-if="faultPointLoading && !selectedFaultPoint"
            class="rounded border border-gray-200 bg-gray-50 p-3 text-sm text-gray-700"
          >
            {{ __("Loading available fault points...") }}
          </div>

          <!-- Fault Point Results -->
          <div
            v-if="faultPointResults.length"
            class="space-y-2"
          >
            <div class="text-xs text-gray-500">
              {{
                faultPointSearch
                  ? __(
                      "Matching fault points. Select the closest affected location.",
                    )
                  : __(
                      "Available fault points. Scroll or search to find the closest affected location.",
                    )
              }}
            </div>

            <div
              class="max-h-80 space-y-2 overflow-y-auto rounded border border-gray-200 p-2"
            >
              <button
                v-for="row in faultPointResults"
                :key="row.name"
                type="button"
                class="block w-full rounded border border-gray-200 px-3 py-2 text-left text-sm hover:bg-gray-50"
                @click="selectFaultPoint(row)"
              >
                <span class="block font-medium text-gray-900">
                  {{ row.location_name }}
                </span>

                <span class="block text-xs text-gray-500">
                  {{ row.parent_location }}
                </span>
              </button>
            </div>
          </div>

          <!-- No Fault Point Results -->
          <div
            v-else-if="
              faultPointSearched &&
              !faultPointLoading &&
              !selectedFaultPoint
            "
            class="rounded border border-orange-200 bg-orange-50 p-3 text-sm text-orange-800"
          >
            <div class="font-medium">
              {{ __("No matching fault points found.") }}
            </div>

            <div class="mt-1">
              {{
                __(
                  "Try a shorter search term, choose the nearest known location, or select the closest point you recognise and describe the exact place in the details below.",
                )
              }}
            </div>
          </div>
        </template>
      </div>
      <!-- existing fields -->
      <div
        class="flex flex-col"
        :class="
          (subject.length >= 2 || description.length) &&
          'gap-5'
        "
      >
        <div class="flex flex-col gap-2">
          <span class="block text-sm text-gray-700">
            {{ __("Subject") }}
            <span class="place-self-center text-red-500">
              *
            </span>
          </span>

          <FormControl
            v-model="subject"
            type="text"
            :placeholder="__('A short description')"
          />
        </div>

        <SearchArticles
          v-if="isCustomerPortal"
          :query="subject"
          class="shadow"
        />

        <div v-if="isCustomerPortal">
          <h4
            v-show="
              subject.length <= 2 &&
              description.length === 0
            "
            class="text-p-sm text-gray-500 ml-1"
          >
            {{ __("Please enter a subject to continue") }}
          </h4>

          <TicketTextEditor
            v-show="
              subject.length > 2 ||
              description.length > 0
            "
            ref="editor"
            v-model:attachments="attachments"
            v-model:content="description"
            :placeholder="__('Detailed explanation')"
            expand
            :uploadFunction="
              (file: any) => uploadFunction(file)
            "
          >
            <template #bottom-right>
              <Button
                :label="__('Submit')"
                theme="gray"
                variant="solid"
                :disabled="
                  $refs.editor.editor.isEmpty ||
                  ticket.loading ||
                  !subject
                "
                @click="() => ticket.submit()"
              />
            </template>
          </TicketTextEditor>
        </div>
      </div>

      <!-- for agent portal -->
      <div v-if="!isCustomerPortal">
        <TicketTextEditor
          ref="editor"
          v-model:attachments="attachments"
          v-model:content="description"
          :placeholder="__('Detailed explanation')"
          expand
        >
          <template #bottom-right>
            <Button
              :label="__('Submit')"
              theme="gray"
              variant="solid"
              :disabled="
                $refs.editor.editor.isEmpty ||
                ticket.loading ||
                !subject
              "
              @click="() => ticket.submit()"
            />
          </template>
        </TicketTextEditor>
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { LayoutHeader, UniInput } from "@/components";
import {
  handleLinkFieldUpdate,
  handleSelectFieldUpdate,
  parseField,
  setupCustomizations,
} from "@/composables/formCustomisation";
import { useCustomerPortalProfile } from "@/composables/useCustomerPortalProfile";
import { useAuthStore } from "@/stores/auth";
import { globalStore } from "@/stores/globalStore";
import { capture } from "@/telemetry";
import { Field } from "@/types";
import { isCustomerPortal, uploadFunction } from "@/utils";
import {
  Breadcrumbs,
  Button,
  call,
  createResource,
  FormControl,
  usePageMeta,
} from "frappe-ui";
import { __ } from "@/translation";
import { useOnboarding } from "frappe-ui/frappe";
import sanitizeHtml from "sanitize-html";
import {
  computed,
  defineAsyncComponent,
  onMounted,
  reactive,
  ref,
  watch,
} from "vue";
import { useRoute, useRouter } from "vue-router";
import SearchArticles from "../../components/SearchArticles.vue";
const TicketTextEditor = defineAsyncComponent(
  () => import("./TicketTextEditor.vue"),
);

interface P {
  templateId?: string;
}

const props = withDefaults(defineProps<P>(), {
  templateId: "",
});

const route = useRoute();
const router = useRouter();
const { $dialog } = globalStore();
const { updateOnboardingStep } = useOnboarding("helpdesk");
const { isManager, userId: userID } = useAuthStore();

const subject = ref("");
const description = ref("");
const attachments = ref([]);
const templateFields = reactive({});
const customerTicketType = ref<"" | "Faults" | "Service Request">("");

const { profile: customerPortalProfile } = useCustomerPortalProfile();

const portalPrimaryStyle = computed(() =>
  customerPortalProfile.value.primary_colour
    ? {
        backgroundColor:
          customerPortalProfile.value.primary_colour,
      }
    : {},
);

const portalAccentStyle = computed(() =>
  customerPortalProfile.value.accent_colour
    ? {
        backgroundColor:
          customerPortalProfile.value.accent_colour,
      }
    : {},
);

const portalAccentTextStyle = computed(() =>
  customerPortalProfile.value.accent_colour
    ? {
        color:
          customerPortalProfile.value.accent_colour,
      }
    : {},
);

const portalForegroundStyle = computed(() =>
  customerPortalProfile.value.foreground_colour
    ? {
        color:
          customerPortalProfile.value.foreground_colour,
      }
    : {},
);

const faultPointCategories = [
  "Buildings",
  "Network Nodes",
  "Links",
  "Areas",
  "Other",
  "Residents",
];

const customerCampuses = ref<any[]>([]);
const selectedCampus = ref("");
const campusLoading = ref(false);
const campusLoaded = ref(false);
const selectedCampusRecord = computed(() => {
  return (
    customerCampuses.value.find(
      (campus) => campus.name === selectedCampus.value,
    ) || null
  );
});

const selectedCampusIsTerminal = computed(() => {
  const campus = selectedCampusRecord.value;

  return (
    campus?.custom_customer_visibility === "Customer-safe" &&
    campus?.custom_ticket_selectability === "Selectable"
  );
});

const selectedCampusHasCoordinates = computed(() => {
  const latitude = Number(
    selectedCampusRecord.value?.latitude || 0,
  );
  const longitude = Number(
    selectedCampusRecord.value?.longitude || 0,
  );

  return latitude !== 0 && longitude !== 0;
});

const selectedCampusMapUrl = computed(() => {
  if (!selectedCampusHasCoordinates.value) {
    return "";
  }

  const latitude = Number(
    selectedCampusRecord.value?.latitude || 0,
  );
  const longitude = Number(
    selectedCampusRecord.value?.longitude || 0,
  );
  const zoom = 19;

  return `https://www.openstreetmap.org/?mlat=${encodeURIComponent(
    latitude,
  )}&mlon=${encodeURIComponent(
    longitude,
  )}#map=${zoom}/${encodeURIComponent(
    latitude,
  )}/${encodeURIComponent(longitude)}`;
});

const faultPointCategory = ref("Buildings");
const faultPointSearch = ref("");
const faultPointResults = ref([]);
const selectedFaultPoint = ref(null);
const faultPointLoading = ref(false);
const faultPointSearched = ref(false);

const equipmentSearch = ref("");
const equipmentResults = ref([]);
const selectedEquipment = ref(null);
const equipmentLoading = ref(false);
const equipmentSearched = ref(false);

const template = createResource({
  url: "helpdesk.helpdesk.doctype.hd_ticket_template.api.get_one",
  makeParams: () => ({
    name: props.templateId || "Default",
  }),
  auto: true,
  onSuccess: (data) => {
    description.value = data.description_template || "";
    oldFields = window.structuredClone(data.fields || []);
    setupCustomizations(template, {
      doc: templateFields,
      call,
      router,
      $dialog,
      applyFilters,
    });
    setupTemplateFields(data.fields);
  },
});

function setupTemplateFields(fields) {
  fields.forEach((field: Field) => {
    templateFields[field.fieldname] = "";
  });
}

let oldFields = [];

function applyFilters(fieldname: string, filters: any = null) {
  const f: Field = template.data.fields.find((f) => f.fieldname === fieldname);
  if (!f) return;
  if (f.fieldtype === "Select") {
    handleSelectFieldUpdate(f, fieldname, filters, templateFields, oldFields);
  } else if (f.fieldtype === "Link") {
    handleLinkFieldUpdate(f, fieldname, filters, templateFields, oldFields);
  }
}

const customOnChange = computed(() => template.data?._customOnChange);

const visibleFields = computed(() => {
  const fields = template.data?.fields || [];

  return fields
    .filter((field) => {
      // Internal ticket creation remains unchanged.
      if (!isCustomerPortal.value) {
        return true;
      }

      // Preserve the template's customer visibility rules.
      if (field.hide_from_customer) {
        return false;
      }

      // Fault-specific fields only apply when reporting a fault.
      // Also hide them until the customer selects a Ticket Type.
      if (
        customerTicketType.value !== "Faults" &&
        ["custom_severity", "custom_equipment_ref"].includes(
          field.fieldname,
        )
      ) {
        return false;
      }

      return true;
    })
    .map((field) => parseField(field, templateFields));
});

function handleOnFieldChange(e: any, fieldname: string, fieldtype: string) {
  templateFields[fieldname] = e.value;
  const fieldDependentFns = customOnChange.value?.[fieldname];
  if (fieldDependentFns) {
    fieldDependentFns.forEach((fn: Function) => {
      fn(e.value, fieldtype);
    });
  }
}

const selectedFaultPointGeometryType = computed(() => {
  return selectedFaultPoint.value?.custom_kmz_geometry_type || "";
});

const selectedFaultPointIsNonPoint = computed(() => {
  return ["LineString", "Polygon"].includes(
    selectedFaultPointGeometryType.value,
  );
});

const selectedFaultPointLabel = computed(() => {
  if (selectedFaultPointIsNonPoint.value) {
    return __("Selected Fault Asset");
  }

  return __("Selected Fault Point");
});

const selectedFaultPointCampus = computed(() => {
  return selectedCampus.value || "";
});

const selectedFaultPointHasCoordinates = computed(() => {
  const lat = Number(selectedFaultPoint.value?.latitude || 0);
  const lon = Number(selectedFaultPoint.value?.longitude || 0);

  return lat !== 0 && lon !== 0;
});

const selectedFaultPointMapUrl = computed(() => {
  if (!selectedFaultPointHasCoordinates.value) {
    return "";
  }

  const lat = Number(selectedFaultPoint.value?.latitude || 0);
  const lon = Number(selectedFaultPoint.value?.longitude || 0);
  const zoom = 19;

  return `https://www.openstreetmap.org/?mlat=${encodeURIComponent(
    lat,
  )}&mlon=${encodeURIComponent(lon)}#map=${zoom}/${encodeURIComponent(
    lat,
  )}/${encodeURIComponent(lon)}`;
});

function clearEquipmentSelection() {
  selectedEquipment.value = null;
}

function clearEquipmentResults() {
  equipmentResults.value = [];
  equipmentSearched.value = false;
}

function resetEquipmentForLocation() {
  selectedEquipment.value = null;
  equipmentSearch.value = "";
  clearEquipmentResults();
}

function selectEquipment(row: any) {
  selectedEquipment.value = row;
  equipmentResults.value = [];
  equipmentSearched.value = false;
}

async function searchEquipment() {
  if (!selectedFaultPoint.value?.name) {
    resetEquipmentForLocation();
    return;
  }

  equipmentLoading.value = true;
  equipmentSearched.value = true;

  try {
    const rows = await call(
      "telephony.customer_location_lookup.search_customer_equipment",
      {
        location: selectedFaultPoint.value.name,
        txt: equipmentSearch.value,
        page_len: 64,
      },
    );

    equipmentResults.value = rows || [];
  } finally {
    equipmentLoading.value = false;
  }
}

function clearFaultPointSelection() {
  selectedFaultPoint.value = null;
  faultPointResults.value = [];
  faultPointSearched.value = false;
  resetEquipmentForLocation();
}

function clearFaultPointResults() {
  faultPointResults.value = [];
  faultPointSearched.value = false;
}

function resetLocationForCampus() {
  selectedFaultPoint.value = null;
  faultPointSearch.value = "";
  clearFaultPointResults();
  resetEquipmentForLocation();
}

async function handleCampusChange() {
  resetLocationForCampus();

  if (
    selectedCampus.value &&
    !selectedCampusIsTerminal.value
  ) {
    await searchFaultPoints();
  }
}

async function handleFaultPointCategoryChange() {
  selectedFaultPoint.value = null;
  faultPointSearch.value = "";
  clearFaultPointResults();
  resetEquipmentForLocation();

  if (
    isCustomerPortal.value &&
    !selectedCampusIsTerminal.value
  ) {
    await searchFaultPoints();
  }
}

async function selectFaultPoint(row: any) {
  selectedFaultPoint.value = row;
  faultPointResults.value = [];
  faultPointSearched.value = false;

  resetEquipmentForLocation();
  await searchEquipment();
}

async function searchFaultPoints() {
  if (
    isCustomerPortal.value &&
    (
      !selectedCampus.value ||
      selectedCampusIsTerminal.value
    )
  ) {
    clearFaultPointResults();
    return;
  }

  faultPointLoading.value = true;
  faultPointSearched.value = true;

  try {
    const rows = await call(
      "telephony.customer_location_lookup.search_customer_fault_points",
      {
        campus: selectedCampus.value || undefined,
        txt: faultPointSearch.value,
        category: faultPointCategory.value,
        page_len: 64,
      },
    );

    faultPointResults.value = rows || [];
  } finally {
    faultPointLoading.value = false;
  }
}

async function loadCustomerCampuses() {
  campusLoading.value = true;
  campusLoaded.value = false;

  customerCampuses.value = [];
  selectedCampus.value = "";
  resetLocationForCampus();

  try {
    const rows = await call(
      "telephony.customer_location_lookup.get_customer_allowed_campuses",
    );

    customerCampuses.value = rows || [];

    if (customerCampuses.value.length === 1) {
      selectedCampus.value = customerCampuses.value[0].name;
      await searchFaultPoints();
    }
  } finally {
    campusLoading.value = false;
    campusLoaded.value = true;
  }
}

watch(
  isCustomerPortal,
  async (isPortal) => {
    if (!isPortal) {
      return;
    }

    await loadCustomerCampuses();
  },
  { immediate: true },
);

function selectedFaultPointFields() {
  if (!isCustomerPortal.value) {
    return {};
  }

  const campusFields = selectedCampus.value
    ? {
        custom_site_group: selectedCampus.value,
      }
    : {};

  // Service Requests retain their Campus, but must not inherit
  // Fault Point, Fault Asset or equipment-specific classification.
  if (customerTicketType.value !== "Faults") {
    return campusFields;
  }

  if (!selectedFaultPoint.value?.name) {
    return campusFields;
  }

  const equipmentFields = selectedEquipment.value?.name
    ? {
        custom_affected_equipment:
          selectedEquipment.value.name,
      }
    : {};

  if (selectedFaultPointIsNonPoint.value) {
    return {
      ...campusFields,
      custom_fault_asset: selectedFaultPoint.value.name,
      custom_fault_category: faultPointCategory.value,
      ...equipmentFields,
    };
  }

  return {
    ...campusFields,
    custom_site: selectedFaultPoint.value.name,
    custom_fault_asset: selectedFaultPoint.value.name,
    custom_fault_category: faultPointCategory.value,
    ...equipmentFields,
  };
}

function ticketCreationResource(portal: boolean) {
  return createResource({
    url: portal
      ? "telephony.ticket_intake_method.create_portal_ticket"
      : "telephony.ticket_intake_method.create_agent_ticket",
    method: "POST",
    debounce: 300,
    makeParams: () => ({
      doc: {
        description: description.value,
        subject: subject.value,
        template: props.templateId,
        ...templateFields,
        ...selectedFaultPointFields(),

        // Customer Portal classification is explicit.
        // Internal agent creation retains its existing behaviour.
        ...(portal
          ? {
              ticket_type: customerTicketType.value,
              ...(customerTicketType.value === "Service Request"
                ? {
                    custom_request_type: "Other",
                    custom_severity: "",
                    custom_equipment_ref: "",
                  }
                : {}),
            }
          : {}),
      },
      attachments: attachments.value,
    }),
    validate: (params) => {
      if (portal && !customerTicketType.value) {
        return __("Please choose Report a Fault or Request a Service.");
      }

      if (
        portal &&
        params.doc.custom_service_area === "Data Request" &&
        customerTicketType.value !== "Service Request"
      ) {
        return __("Data Requests must be submitted as Service Requests.");
      }
      if (portal && !selectedCampus.value) {
        return __("Please select the affected Campus.");
      }
      const fields = visibleFields.value?.filter((f) => f.required) || [];
      const toVerify = [...fields, "subject", "description"];
      for (const field of toVerify) {
        if (!params.doc[field.fieldname || field]) {
          return `${field.label || field} is required`;
        }
      }
    },
    onSuccess: (data) => {
      router.push({
        name: portal ? "TicketCustomer" : "TicketAgent",
        params: {
          ticketId: data.name,
        },
      });
      if (isManager) {
        updateOnboardingStep("create_first_ticket", true, false, () =>
          localStorage.setItem("firstTicket", data.name),
        );
      }
      // only capture telemetry for customer portal
      if (portal) {
        capture("new_ticket_submitted", {
          data: {
            user: userID,
            ticketID: data.name,
            subject: subject.value,
            description: description.value,
            customFields: templateFields,
          },
        });
      }
    },
  });
}

const portalCreation = ticketCreationResource(true);
const agentCreation = ticketCreationResource(false);
const ticket = computed(() =>
  isCustomerPortal.value ? portalCreation : agentCreation
);

function sanitize(html: string) {
  return sanitizeHtml(html, {
    allowedTags: sanitizeHtml.defaults.allowedTags.concat(["img"]),
  });
}

const breadcrumbs = computed(() => {
  const items = [
    {
      label: isCustomerPortal.value
        ? __("Log a Support Request")
        : __("New Ticket"),
      route: {
        name: isCustomerPortal.value ? "TicketsCustomer" : "TicketsAgent",
      },
    },
    {
      label: __("New Ticket"),
      route: {
        name: "TicketNew",
      },
    },
  ];
  return items;
});

usePageMeta(() => ({
  title: isCustomerPortal.value
    ? __("Log a Support Request")
    : __("New Ticket"),
}));

onMounted(() => {
  capture("new_ticket_page", {
    data: {
      user: userID,
    },
  });
});
</script>
